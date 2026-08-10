"""Read the sealed artifacts back and confront them with the database (#6).

ADR D3 §4 justifies the `.zst` + `.sha256` sidecar as the anchor "for
off-database verifiability and external archival", but nothing in the repository
ever read them again: `verify.py` contains no `Path`, `open`, `read_bytes` or
`zstandard`, and it takes each segment's master hash out of `payload_json` — the
same database it is auditing. The sidecar over the compressed bytes was checked
nowhere at all.

So the attacker `verify.py` declares it covers — file-level writes to `state.db`,
which bypass the RAISE triggers — controlled BOTH sides of the comparison. They
could also truncate the tail of the chain, or swap `state.db` for a freshly
migrated one, and verify had nothing to contrast it against; meanwhile the
artifact, which may live on another mount or an offsite copy beyond their reach,
held the proof of the deleted rows and nobody looked at it.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import zstandard
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import video_uploaded
from tubekit.audit.log import append_event
from tubekit.audit.seal import seal_segment
from tubekit.audit.segments import verify_segments


def _append_n(engine: Engine, n: int, start_occurred: int = 1) -> None:
    for i in range(n):
        et, payload = video_uploaded(
            video_id=f"v{i}", idempotency_key=f"k{i}", ai_disclosure=True,
            video_sha256=f"{i:064d}",
        )
        append_event(
            engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
            channel_alias="alpha", channel_id="UC1234567890", occurred_at=start_occurred + i,
        )


@pytest.fixture
def sealed(engine: Engine, tmp_path: Path):  # type: ignore[no-untyped-def]
    """Four events sealed into `<tmp>/segments/audit_seg_0.jsonl.zst`."""
    _append_n(engine, 4)
    out = tmp_path / "segments"
    result = seal_segment(engine, segment_index=0, from_seq=1, to_seq=4, out_dir=out)
    return engine, out, result


def _problems(result) -> list[str]:  # type: ignore[no-untyped-def]
    return [p for v in result.verdicts for p in v.problems]


def _delete_rows_at_file_level(engine: Engine, seqs: list[int]) -> None:
    """Excise rows the way the threat model says an attacker would: straight at
    the file, with the append-only triggers dropped."""
    raw = sqlite3.connect(engine.url.database or "")
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_delete")
        raw.executemany("DELETE FROM audit_events WHERE seq = ?", [(s,) for s in seqs])
        raw.commit()
    finally:
        raw.close()


def test_intact_artifact_and_database_agree(sealed) -> None:  # type: ignore[no-untyped-def]
    engine, out, _ = sealed
    result = verify_segments(engine, seg_dir=out)

    assert result.ok is True
    assert result.segments_checked == 1
    assert _problems(result) == []


def test_an_empty_directory_is_not_a_pass(engine: Engine, tmp_path: Path) -> None:
    """Zero segments checked must not read as "all segments verified" — that is a
    failure wearing the shape of a success, and the whole point here is catching
    an artifact that went missing."""
    tmp_path.joinpath("segments").mkdir()
    result = verify_segments(engine, seg_dir=tmp_path / "segments")

    assert result.segments_checked == 0
    assert result.ok is False


def test_rows_deleted_from_the_database_are_caught_by_the_artifact(sealed) -> None:  # type: ignore[no-untyped-def]
    """THE case this exists for. The attacker excises rows from state.db at the
    file level; the chain in the database is then self-consistent from their
    point of view, but the artifact still holds the rows they removed."""
    engine, out, _ = sealed
    _delete_rows_at_file_level(engine, [2, 3])

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    problems = _problems(result)
    assert any("seq=2" in p and "absent" in p for p in problems)
    assert any("seq=3" in p and "absent" in p for p in problems)


def test_a_row_altered_in_the_database_is_caught(sealed) -> None:  # type: ignore[no-untyped-def]
    engine, out, _ = sealed
    raw = sqlite3.connect(engine.url.database or "")
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        raw.execute("UPDATE audit_events SET actor_id = 'someone-else' WHERE seq = 2")
        raw.commit()
    finally:
        raw.close()

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    assert any("seq=2" in p and "differs" in p for p in _problems(result))


def test_a_swapped_database_is_caught(engine: Engine, tmp_path: Path, migrate_db) -> None:  # type: ignore[no-untyped-def]
    """Replacing state.db with a freshly migrated one leaves a perfectly valid,
    perfectly empty chain. Only the artifact says otherwise."""
    from tubekit.db import make_engine

    _append_n(engine, 3)
    out = tmp_path / "segments"
    seal_segment(engine, segment_index=0, from_seq=1, to_seq=3, out_dir=out)

    fresh_path = tmp_path / "fresh.db"
    migrate_db(fresh_path)
    fresh = make_engine(str(fresh_path))

    result = verify_segments(fresh, seg_dir=out)

    assert result.ok is False
    assert len([p for p in _problems(result) if "absent" in p]) == 3


def test_a_tampered_artifact_fails_its_own_sidecar(sealed) -> None:  # type: ignore[no-untyped-def]
    engine, out, _ = sealed
    seg = out / "audit_seg_0.jsonl.zst"
    seg.write_bytes(seg.read_bytes() + b"junk")

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    assert any("sidecar" in p for p in _problems(result))


def test_a_missing_sidecar_is_a_problem_not_a_skip(sealed) -> None:  # type: ignore[no-untyped-def]
    engine, out, _ = sealed
    (out / "audit_seg_0.jsonl.zst.sha256").unlink()

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    assert any("sidecar" in p for p in _problems(result))


def test_a_rewritten_artifact_row_fails_its_own_hash(sealed) -> None:  # type: ignore[no-untyped-def]
    """Rewriting the artifact AND its sidecar still fails: each row's `row_hash`
    is recomputed from its own components, so the forgery has to be internally
    consistent too."""
    engine, out, _ = sealed
    seg = out / "audit_seg_0.jsonl.zst"
    raw = zstandard.ZstdDecompressor().decompress(seg.read_bytes(), max_output_size=1 << 20)
    lines = raw.decode("utf-8").splitlines()
    row = json.loads(lines[1])
    row["actor_id"] = "someone-else"  # row_hash left untouched
    lines[1] = json.dumps(row, sort_keys=True, separators=(",", ":"))
    forged = zstandard.ZstdCompressor(level=10).compress(
        ("\n".join(lines) + "\n").encode("utf-8")
    )
    seg.write_bytes(forged)
    (out / "audit_seg_0.jsonl.zst.sha256").write_text(
        f"{hashlib.sha256(forged).hexdigest()}  {seg.name}\n"
    )

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    assert any("row_hash" in p for p in _problems(result))


def test_a_malformed_row_is_a_problem_not_a_crash(sealed) -> None:  # type: ignore[no-untyped-def]
    """`{"seq": null, ...}` (a truncated write, or an attacker probing the
    verifier) must be reported as THAT artifact's corruption — not raise
    TypeError out of verify_segments, aborting the sweep so every later
    artifact goes unchecked and the operator gets a traceback instead of a
    verdict."""
    engine, out, _ = sealed
    seg = out / "audit_seg_0.jsonl.zst"
    raw = zstandard.ZstdDecompressor().decompress(seg.read_bytes(), max_output_size=1 << 20)
    lines = raw.decode("utf-8").splitlines()
    row = json.loads(lines[1])
    row["seq"] = None  # valid JSON, malformed field
    lines[1] = json.dumps(row, sort_keys=True, separators=(",", ":"))
    forged = zstandard.ZstdCompressor(level=10).compress(
        ("\n".join(lines) + "\n").encode("utf-8")
    )
    seg.write_bytes(forged)
    (out / "audit_seg_0.jsonl.zst.sha256").write_text(
        f"{hashlib.sha256(forged).hexdigest()}  {seg.name}\n"
    )

    # A second, intact artifact behind the corrupt one in directory order: the
    # sweep must reach it.
    _append_n(engine, 4, start_occurred=100)  # seq 6..9 (5 is the seal event)
    seal_segment(engine, segment_index=1, from_seq=6, to_seq=9, out_dir=out)

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    assert result.segments_checked == 2  # the corrupt one did not stop the sweep
    assert any("audit_seg_0" in p and "malformed" in p for p in _problems(result))
    seg1_verdict = next(v for v in result.verdicts if "seg_1" in v.path.name)
    assert seg1_verdict.ok is True


def test_a_decompression_bomb_is_refused(engine: Engine, tmp_path: Path) -> None:
    """In this flow the artifact is UNTRUSTED input — it is what we are checking
    the database against — so it must not be able to exhaust memory."""
    out = tmp_path / "segments"
    out.mkdir()
    seg = out / "audit_seg_0.jsonl.zst"
    bomb = zstandard.ZstdCompressor(level=10).compress(b"\0" * (8 << 20))
    seg.write_bytes(bomb)
    (out / "audit_seg_0.jsonl.zst.sha256").write_text(
        f"{hashlib.sha256(bomb).hexdigest()}  {seg.name}\n"
    )

    result = verify_segments(engine, seg_dir=out, max_decompressed_bytes=1 << 10)

    assert result.ok is False
    assert any("too large" in p or "decompress" in p for p in _problems(result))


def test_the_directory_listing_drives_the_check_not_the_seal_events(sealed) -> None:  # type: ignore[no-untyped-def]
    """Deleting the seal events must not hide a segment.

    Driving the loop off `audit.segment_sealed` rows would let a truncated tail
    conceal exactly the segments worth checking — the database would nominate
    which of its own artifacts get examined.
    """
    engine, out, _ = sealed
    raw = sqlite3.connect(engine.url.database or "")
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_delete")
        raw.execute("DELETE FROM audit_events WHERE event_type = 'audit.segment_sealed'")
        raw.commit()
    finally:
        raw.close()

    result = verify_segments(engine, seg_dir=out)

    assert result.segments_checked == 1  # still examined
    assert result.ok is False
    assert any("seal event" in p for p in _problems(result))


def test_master_hash_disagreement_is_reported(sealed) -> None:  # type: ignore[no-untyped-def]
    engine, out, _ = sealed
    with engine.connect() as conn:
        seal_seq = conn.execute(
            text("SELECT seq FROM audit_events WHERE event_type = 'audit.segment_sealed'")
        ).scalar_one()
    raw = sqlite3.connect(engine.url.database or "")
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        payload = json.loads(
            raw.execute(
                "SELECT payload_json FROM audit_events WHERE seq = ?", (seal_seq,)
            ).fetchone()[0]
        )
        payload["segment_master_hash"] = "0" * 64
        raw.execute(
            "UPDATE audit_events SET payload_json = ? WHERE seq = ?",
            (json.dumps(payload, sort_keys=True, separators=(",", ":")), seal_seq),
        )
        raw.commit()
    finally:
        raw.close()

    result = verify_segments(engine, seg_dir=out)

    assert result.ok is False
    assert any("master hash" in p for p in _problems(result))
