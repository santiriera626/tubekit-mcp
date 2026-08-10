"""Verify sealed segment artifacts against the database (ADR D3 §4, audit #6).

ADR D3 §4 justifies the `.zst` + `.sha256` sidecar as the anchor "for
off-database verifiability and external archival", and `seal_segment` writes them
faithfully — but nothing ever read them back. `verify.py` takes each segment's
master hash out of `payload_json`, i.e. out of the same database it is auditing,
and the sidecar over the compressed bytes was checked nowhere at all.

That left the attacker `verify.py` declares it covers — file-level writes to
`state.db`, which bypass the RAISE triggers — holding BOTH sides of the
comparison. They could equally truncate the tail of the chain or swap `state.db`
for a freshly migrated one, and verify had nothing to contrast it against. The
artifact, meanwhile, may live on another mount or an offsite copy beyond their
reach, and it holds the proof of every row they removed.

This module is purely additive: it does not touch `verify_chain`, `seal_segment`,
`compute_row_hash` or `VerifyResult`. Two properties are deliberate:

- **The directory listing drives the loop, not the seal events.** Driving it off
  `audit.segment_sealed` rows would let a truncated tail conceal exactly the
  segments worth checking — the database would get to nominate which of its own
  artifacts are examined.
- **The artifact is untrusted input here.** It is the thing being read to check
  the database, so decompression is bounded: an artifact an attacker can write is
  an artifact that can be a decompression bomb.

An artifact sitting next to `state.db` is controlled by whoever controls
`state.db`, so it proves nothing on its own. `docs/runbooks/audit-verify.md`
covers copying segments off the machine.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import zstandard
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import EventType
from tubekit.audit.log import compute_row_hash

SEGMENT_GLOB = "audit_seg_*.jsonl.zst"

DEFAULT_MAX_DECOMPRESSED_BYTES = 512 * 1024 * 1024
"""Ceiling on a single decompressed segment. 50 000 rows (SEAL_ROW_THRESHOLD) of
audit JSON land far below this; the bound exists for the artifact an attacker
wrote, not for the one we did."""


@dataclass(frozen=True)
class SegmentVerdict:
    path: Path
    ok: bool
    row_count: int
    problems: list[str]


@dataclass(frozen=True)
class SegmentsResult:
    ok: bool
    segments_checked: int
    verdicts: list[SegmentVerdict]


def _bounded_decompress(compressed: bytes, limit: int) -> bytes | None:
    """Decompress under a hard output bound, or None if it would exceed it.

    `ZstdDecompressor.decompress(max_output_size=...)` is NOT the bound it looks
    like: the argument is only consulted when the frame does not declare its
    content size, and a frame written by `ZstdCompressor.compress` always does —
    so a 274-byte artifact declaring 8 MiB decompresses in full, `max_output_size`
    notwithstanding (verified against zstandard in this environment). Both cases
    are therefore handled explicitly: check the declared size when there is one,
    and stream with a ceiling when there is not.
    """
    try:
        declared = zstandard.frame_content_size(compressed)
    except zstandard.ZstdError:
        return None
    if declared > limit:
        return None
    if declared >= 0:
        try:
            return bytes(zstandard.ZstdDecompressor().decompress(compressed))
        except zstandard.ZstdError:
            return None
    # Unknown size (streamed frame): read one byte past the ceiling to tell
    # "exactly at the limit" from "over it".
    try:
        reader = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(compressed))
        out = reader.read(limit + 1)
    except zstandard.ZstdError:
        return None
    return None if len(out) > limit else bytes(out)


def _sidecar_digest(sidecar: Path) -> str | None:
    """The hex digest recorded in a `.sha256` sidecar, or None if unreadable."""
    try:
        first = sidecar.read_text(encoding="utf-8").split()
    except OSError:
        return None
    return first[0] if first else None


def _db_row_hashes(engine: Engine, seqs: list[int]) -> dict[int, str]:
    """`seq -> hash RECOMPUTED from what the database currently holds`.

    Recomputed rather than read out of the `row_hash` column, and that difference
    is the whole point: an attacker editing `state.db` at the file level can
    rewrite `actor_id` and leave `row_hash` alone, in which case comparing stored
    hashes finds two identical values and reports agreement while the recorded
    actor has silently changed. Recomputing compares the CONTENT of both sides.
    """
    if not seqs:
        return {}
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT seq, occurred_at, event_type, actor_type, actor_id, "
                "channel_alias, channel_id, payload_json, prev_hash FROM audit_events "
                f"WHERE seq IN ({', '.join(str(int(s)) for s in seqs)})"
            )
        ).fetchall()
    return {
        int(r.seq): compute_row_hash(
            prev_hash=str(r.prev_hash),
            seq=int(r.seq),
            occurred_at=int(r.occurred_at),
            event_type=str(r.event_type),
            actor_type=str(r.actor_type),
            actor_id=str(r.actor_id),
            channel_alias=None if r.channel_alias is None else str(r.channel_alias),
            channel_id=None if r.channel_id is None else str(r.channel_id),
            canonical=str(r.payload_json),
        )
        for r in rows
    }


def _sealed_master_hashes(engine: Engine) -> dict[int, str]:
    """`segment_index -> segment_master_hash` from the seal events on record."""
    out: dict[int, str] = {}
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT payload_json FROM audit_events WHERE event_type = :et ORDER BY seq"
            ),
            {"et": EventType.SEGMENT_SEALED.value},
        ).fetchall()
    for r in rows:
        payload = json.loads(r.payload_json)
        out[int(payload["segment_index"])] = str(payload["segment_master_hash"])
    return out


def _segment_index(path: Path) -> int | None:
    """The `<n>` of `audit_seg_<n>.jsonl.zst`, or None if the name does not fit."""
    stem = path.name.removeprefix("audit_seg_").removesuffix(".jsonl.zst")
    return int(stem) if stem.isdigit() else None


def _read_rows(
    path: Path, *, max_decompressed_bytes: int, problems: list[str]
) -> list[dict[str, Any]] | None:
    """Decompress and parse one artifact, or None with `problems` appended."""
    sidecar = path.with_name(path.name + ".sha256")
    expected = _sidecar_digest(sidecar)
    if expected is None:
        problems.append(f"{path.name}: sidecar {sidecar.name} is missing or unreadable")
        return None

    compressed = path.read_bytes()
    actual = hashlib.sha256(compressed).hexdigest()
    if actual != expected:
        problems.append(
            f"{path.name}: sidecar digest mismatch (recorded {expected[:16]}…, "
            f"computed {actual[:16]}…)"
        )
        return None

    raw = _bounded_decompress(compressed, max_decompressed_bytes)
    if raw is None:
        problems.append(
            f"{path.name}: refusing to decompress — larger than the "
            f"{max_decompressed_bytes} byte bound, or corrupt"
        )
        return None

    rows: list[dict[str, Any]] = []
    for lineno, line in enumerate(raw.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError as exc:
            problems.append(f"{path.name}: line {lineno} is not valid JSON: {exc}")
            return None
    return rows


def _check_rows(
    name: str, rows: list[dict[str, Any]], db_hashes: dict[int, str], problems: list[str]
) -> str:
    """Check each row against itself and the database; return the master hash.

    The master hash is accumulated over the RECOMPUTED row hashes, exactly as
    `compute_segment_master_hash` does over the database, so the two are directly
    comparable.
    """
    master = hashlib.sha256()
    for row in rows:
        seq = int(row["seq"])
        recomputed = compute_row_hash(
            prev_hash=str(row["prev_hash"]),
            seq=seq,
            occurred_at=int(row["occurred_at"]),
            event_type=str(row["event_type"]),
            actor_type=str(row["actor_type"]),
            actor_id=str(row["actor_id"]),
            channel_alias=None if row["channel_alias"] is None else str(row["channel_alias"]),
            channel_id=None if row["channel_id"] is None else str(row["channel_id"]),
            canonical=str(row["payload_json"]),
        )
        master.update(recomputed.encode("utf-8"))

        if recomputed != str(row["row_hash"]):
            # The artifact contradicts itself: whoever rewrote a field did not
            # (or could not) rebuild the hash to match.
            problems.append(
                f"{name}: seq={seq} row_hash in the artifact does not match its own contents"
            )
            continue

        live = db_hashes.get(seq)
        if live is None:
            problems.append(
                f"{name}: seq={seq} is in the sealed artifact but absent from the database"
            )
        elif live != recomputed:
            problems.append(
                f"{name}: seq={seq} differs between the artifact and the database"
            )
    return master.hexdigest()


def verify_segments(
    engine: Engine,
    *,
    seg_dir: Path,
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
) -> SegmentsResult:
    """Confront every sealed artifact in ``seg_dir`` with the live database.

    Per artifact: check the `.sha256` sidecar over the compressed bytes,
    decompress under a bound, recompute every row hash from the row's own
    components, recompute the segment master hash, and report any row present in
    the artifact but missing or different in the database — plus any disagreement
    with the master hash the seal event recorded.

    An empty directory is NOT a pass: zero segments checked would read as "all
    segments verified", and an artifact that has gone missing is precisely what
    this is meant to surface.
    """
    paths = sorted(seg_dir.glob(SEGMENT_GLOB)) if seg_dir.is_dir() else []
    sealed = _sealed_master_hashes(engine)

    verdicts: list[SegmentVerdict] = []
    for path in paths:
        problems: list[str] = []
        rows = _read_rows(
            path, max_decompressed_bytes=max_decompressed_bytes, problems=problems
        )
        if rows is None:
            verdicts.append(SegmentVerdict(path=path, ok=False, row_count=0, problems=problems))
            continue

        try:
            db_hashes = _db_row_hashes(engine, [int(r["seq"]) for r in rows])
            master = _check_rows(path.name, rows, db_hashes, problems)
        except (KeyError, TypeError, ValueError) as exc:
            # The artifact is untrusted input: a null/missing/mistyped field
            # (truncated write, or an attacker probing the verifier) is THAT
            # artifact's corruption — never a traceback that aborts the sweep
            # with every later artifact unchecked.
            problems.append(f"{path.name}: malformed row in artifact: {exc!r}")
            verdicts.append(
                SegmentVerdict(path=path, ok=False, row_count=len(rows), problems=problems)
            )
            continue

        index = _segment_index(path)
        recorded = sealed.get(index) if index is not None else None
        if recorded is None:
            problems.append(
                f"{path.name}: no seal event on record for this segment "
                "(the artifact exists but the database does not admit sealing it)"
            )
        elif recorded != master:
            problems.append(
                f"{path.name}: segment master hash disagrees with the seal event "
                f"(event {recorded[:16]}…, artifact {master[:16]}…)"
            )

        verdicts.append(
            SegmentVerdict(
                path=path, ok=not problems, row_count=len(rows), problems=problems
            )
        )

    ok = bool(verdicts) and all(v.ok for v in verdicts)
    return SegmentsResult(ok=ok, segments_checked=len(verdicts), verdicts=verdicts)
