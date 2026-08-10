from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import zstandard
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import EventType, video_uploaded
from tubekit.audit.log import append_event
from tubekit.audit.seal import (
    SEAL_ROW_THRESHOLD,
    SealIntegrityError,
    SealResult,
    compute_segment_master_hash,
    export_window,
    seal_segment,
)
from tubekit.audit.verify import verify_chain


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


def _row_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one())


def test_threshold_constant() -> None:
    assert SEAL_ROW_THRESHOLD == 50_000


def test_seal_segment_writes_zst_and_sidecar(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 4)
    result = seal_segment(engine, segment_index=0, from_seq=1, to_seq=4, out_dir=tmp_path)
    assert isinstance(result, SealResult)
    seg = tmp_path / "audit_seg_0.jsonl.zst"
    sidecar = tmp_path / "audit_seg_0.jsonl.zst.sha256"
    assert seg.exists()
    assert sidecar.exists()
    # sidecar holds sha256 of the .zst bytes
    expected = hashlib.sha256(seg.read_bytes()).hexdigest()
    assert sidecar.read_text().split()[0] == expected


def test_seal_segment_decompresses_to_jsonl(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 3)
    seal_segment(engine, segment_index=0, from_seq=1, to_seq=3, out_dir=tmp_path)
    raw = (tmp_path / "audit_seg_0.jsonl.zst").read_bytes()
    decompressed = zstandard.ZstdDecompressor().decompress(raw, max_output_size=1 << 20)
    lines = decompressed.decode("utf-8").splitlines()
    assert len(lines) == 3
    first = json.loads(lines[0])
    assert first["seq"] == 1
    assert first["event_type"] == "video.uploaded"


def test_seal_appends_seal_event_and_does_not_delete_rows(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 4)
    before = _row_count(engine)
    result = seal_segment(engine, segment_index=0, from_seq=1, to_seq=4, out_dir=tmp_path)
    after = _row_count(engine)
    # Rows are NOT deleted (ADR D3 section 4); a seal event is appended (+1 row).
    assert after == before + 1
    with engine.connect() as conn:
        ev = conn.execute(
            text(
                "SELECT event_type, payload_json FROM audit_events "
                "ORDER BY seq DESC LIMIT 1"
            )
        ).first()
    assert ev is not None
    assert ev.event_type == EventType.SEGMENT_SEALED.value
    payload = json.loads(ev.payload_json)
    assert payload["segment_master_hash"] == result.segment_master_hash
    assert payload["segment_master_hash"] == compute_segment_master_hash(
        engine, from_seq=1, to_seq=4
    )


def test_chain_still_verifies_after_seal(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 4)
    seal_segment(engine, segment_index=0, from_seq=1, to_seq=4, out_dir=tmp_path)
    _append_n(engine, 2, start_occurred=500)
    assert verify_chain(engine).ok is True
    assert verify_chain(engine, trust_seals=True).ok is True


def test_export_window_jsonl(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 5)
    out = tmp_path / "export.jsonl"
    n = export_window(engine, from_unix_nanos=1, to_unix_nanos=3, fmt="jsonl", out_path=out)
    assert n == 3
    lines = out.read_text().splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["seq"] == 1


def test_export_window_csv(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 5)
    out = tmp_path / "export.csv"
    n = export_window(engine, from_unix_nanos=1, to_unix_nanos=5, fmt="csv", out_path=out)
    assert n == 5
    with out.open() as fh:
        reader = csv.DictReader(fh)
        rows = list(reader)
    assert len(rows) == 5
    assert rows[0]["event_type"] == "video.uploaded"
    assert "row_hash" in (reader.fieldnames or [])  # full row exported for archival


def test_export_round_trip_jsonl_preserves_hashes(engine: Engine, tmp_path: Path) -> None:
    _append_n(engine, 4)
    out = tmp_path / "rt.jsonl"
    export_window(engine, from_unix_nanos=1, to_unix_nanos=4, fmt="jsonl", out_path=out)
    with engine.connect() as conn:
        db_hashes = [
            str(r.row_hash)
            for r in conn.execute(text("SELECT row_hash FROM audit_events ORDER BY seq"))
        ]
    file_hashes = [json.loads(line)["row_hash"] for line in out.read_text().splitlines()]
    assert file_hashes == db_hashes


def _tamper_payload_direct(engine: Engine, seq: int, new_payload_json: str) -> None:
    """Edit a row the way someone holding the .db file would: triggers dropped first.

    Same shape as `_tamper_payload` in test_verify.py — a separate sqlite3
    connection, because the live engine's RAISE triggers would (correctly)
    refuse the UPDATE.
    """
    raw = sqlite3.connect(engine.url.database or "")
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        raw.execute(
            "UPDATE audit_events SET payload_json = ? WHERE seq = ?",
            (new_payload_json, seq),
        )
        raw.commit()
    finally:
        raw.close()


def test_sealing_refuses_a_segment_whose_chain_is_already_broken(
    engine: Engine, tmp_path: Path
) -> None:
    """A seal must not certify rows nobody checked.

    The master hash was computed over whatever the table held at that instant,
    so sealing a tampered window minted a valid, chained, unprivileged seal for
    it — and `verify --trust-seals` then SKIPPED those rows entirely and printed
    OK. Since the table is append-only, that false seal could never be taken
    back. This is not an anti-attacker control (someone who can write the file
    can do plenty); it closes the path where a legitimate command launders a
    corruption it should have refused to look at.
    """
    _append_n(engine, 5)
    _tamper_payload_direct(engine, 3, '{"video_id":"forged"}')
    assert verify_chain(engine).ok is False  # the corruption is there to begin with

    with pytest.raises(SealIntegrityError) as excinfo:
        seal_segment(engine, segment_index=0, from_seq=1, to_seq=5, out_dir=tmp_path)

    assert excinfo.value.first_divergent_seq == 3
    # And nothing was written: no seal event, no artefact.
    with engine.connect() as conn:
        sealed = conn.execute(
            text("SELECT COUNT(*) FROM audit_events WHERE event_type='audit.segment_sealed'")
        ).scalar_one()
    assert sealed == 0
    assert list(tmp_path.glob("audit_seg_*")) == []


def test_sealing_refuses_an_empty_window(engine: Engine, tmp_path: Path) -> None:
    """An empty seal would mark rows trusted-through a range that holds nothing.

    `verify --trust-seals` reads the highest `to_seq` it finds and skips
    everything up to it, so one seal over a window with no rows blinds the
    verifier for good.
    """
    _append_n(engine, 3)

    with pytest.raises(SealIntegrityError):
        seal_segment(engine, segment_index=0, from_seq=900, to_seq=999, out_dir=tmp_path)


def test_verify_reports_not_ok_when_it_checked_nothing(engine: Engine) -> None:
    """Zero rows checked is not a verified chain; it is an unanswered question."""
    _append_n(engine, 3)

    result = verify_chain(engine, from_seq=500, to_seq=600)

    assert result.rows_checked == 0
    assert result.ok is False


def test_seal_artefacts_are_not_world_readable(engine: Engine, tmp_path: Path) -> None:
    """They hold the full event payloads, so the default 0644 was too generous."""
    import stat

    _append_n(engine, 3)
    out_dir = tmp_path / "seals"
    result = seal_segment(engine, segment_index=0, from_seq=1, to_seq=3, out_dir=out_dir)

    sidecar = out_dir / f"{result.export_path.name}.sha256"
    for path in (result.export_path, sidecar):
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o077 == 0, f"{path.name} is {oct(mode)}, readable beyond its owner"
