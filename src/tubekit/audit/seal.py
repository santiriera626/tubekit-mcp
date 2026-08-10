"""Audit segment sealing & export (ADR D3 section 4).

Sealing exports a contiguous segment of the audit log to a compressed JSONL artifact
(``audit_seg_<n>.jsonl.zst``) with a ``.sha256`` sidecar over the compressed bytes,
then appends an ``audit.segment_sealed`` event carrying the segment's master hash.
Sealing NEVER deletes in-table rows (ADR D3 section 4) — the RAISE triggers
(migration 0001) would refuse it, and off-database export is for archival + verify
short-circuit, not pruning.

Trigger conditions (ADR D3 section 4): every ``SEAL_ROW_THRESHOLD`` (50 000) rows OR
every calendar month (``America/Los_Angeles``), whichever first. The decision of
*when* to seal is policy invoked by the CLI / a future timer; this module performs the
seal.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import zstandard
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import segment_sealed
from tubekit.audit.log import append_event, compute_row_hash

SEAL_ROW_THRESHOLD = 50_000
"""Maximum live rows before a seal is due (ADR D3 section 4)."""

_EXPORT_COLUMNS = (
    "seq",
    "occurred_at",
    "event_type",
    "channel_alias",
    "channel_id",
    "actor_type",
    "actor_id",
    "payload_json",
    "prev_hash",
    "row_hash",
)

ExportFormat = Literal["jsonl", "csv"]


@dataclass(frozen=True)
class SealResult:
    segment_index: int
    from_seq: int
    to_seq: int
    row_count: int
    segment_master_hash: str
    export_path: Path
    sidecar_path: Path


def compute_segment_master_hash(engine: Engine, *, from_seq: int, to_seq: int) -> str:
    """Return the master hash summarizing rows ``[from_seq, to_seq]`` inclusive.

    The master hash is the sha256 over each row's hash, recomputed from that row's
    stored components (``prev_hash``, ``seq``, ``occurred_at``, ``event_type``, the
    attribution columns and ``payload_json``) in ``seq`` order. Recomputing — rather than
    trusting the stored ``row_hash`` column — means file-level tampering of any sealed
    row's content (payload *or* attribution) shifts the master hash away from the value
    committed by the seal event, so verify's short-circuit detects it.
    """
    h = hashlib.sha256()
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT seq, occurred_at, event_type, actor_type, actor_id, "
                "channel_alias, channel_id, payload_json, prev_hash "
                "FROM audit_events "
                "WHERE seq >= :f AND seq <= :t ORDER BY seq"
            ),
            {"f": from_seq, "t": to_seq},
        )
        for r in rows:
            recomputed = compute_row_hash(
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
            h.update(recomputed.encode("utf-8"))
    return h.hexdigest()


def _fetch_rows(engine: Engine, *, where: str, params: dict[str, int]) -> list[dict[str, object]]:
    cols = ", ".join(_EXPORT_COLUMNS)
    with engine.connect() as conn:
        result = conn.execute(
            text(f"SELECT {cols} FROM audit_events{where} ORDER BY seq"), params
        )
        return [dict(r._mapping) for r in result]


def _private_open(path: Path, mode: str, **kwargs: Any) -> Any:
    """Open ``path`` for writing, created 0600 rather than whatever umask says.

    Audit exports and seal artefacts contain the full event payloads. Created
    through the usual write helpers they landed 0644 inside a 0755 directory,
    i.e. readable by every account on the host.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    return os.fdopen(os.open(str(path), flags, 0o600), mode, **kwargs)


def export_window(
    engine: Engine,
    *,
    from_unix_nanos: int,
    to_unix_nanos: int,
    fmt: ExportFormat,
    out_path: Path,
) -> int:
    """Export rows whose ``occurred_at`` is in ``[from, to]`` to ``out_path``.

    Returns the number of rows written. ``jsonl`` writes one JSON object per line;
    ``csv`` writes a header + one row per record. The full row (including ``row_hash``
    and ``prev_hash``) is exported so the artifact is independently verifiable.
    """
    rows = _fetch_rows(
        engine,
        where=" WHERE occurred_at >= :f AND occurred_at <= :t",
        params={"f": from_unix_nanos, "t": to_unix_nanos},
    )
    # Audit artefacts carry the full event payloads; 0644 in a 0755 directory
    # made them readable by every account on the box.
    if fmt == "jsonl":
        with _private_open(out_path, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, sort_keys=True, separators=(",", ":")))
                fh.write("\n")
    else:  # csv
        with _private_open(out_path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(_EXPORT_COLUMNS))
            writer.writeheader()
            for row in rows:
                writer.writerow(row)
    return len(rows)


class SealIntegrityError(Exception):
    """Refusal to seal: the window is broken, or holds nothing to seal.

    A seal is a certification, and the master hash used to be computed over
    whatever the table happened to hold, checking nothing first. Sealing a
    tampered window therefore minted a valid, well-chained seal for it, and
    `verify --trust-seals` then skipped exactly those rows and printed OK — on
    an append-only table, where the false seal can never be withdrawn.
    """

    def __init__(self, message: str, *, first_divergent_seq: int | None = None) -> None:
        super().__init__(message)
        self.first_divergent_seq = first_divergent_seq


def seal_segment(
    engine: Engine,
    *,
    segment_index: int,
    from_seq: int,
    to_seq: int,
    out_dir: Path,
) -> SealResult:
    """Seal rows ``[from_seq, to_seq]`` to ``audit_seg_<segment_index>.jsonl.zst``.

    Writes the compressed segment + a ``.sha256`` sidecar over the compressed bytes,
    then appends an ``audit.segment_sealed`` event carrying the segment master hash.
    Does NOT delete any row (ADR D3 section 4).
    """
    # Local import: verify imports compute_segment_master_hash from this module,
    # so a module-level import here would be a cycle.
    from tubekit.audit.verify import verify_chain

    rows = _fetch_rows(
        engine,
        where=" WHERE seq >= :f AND seq <= :t",
        params={"f": from_seq, "t": to_seq},
    )
    if not rows:
        # An empty seal still records a to_seq, and verify skips everything up to
        # the highest to_seq it finds — so one seal over an empty window blinds
        # the verifier permanently, and append-only means it cannot be undone.
        raise SealIntegrityError(
            f"refusing to seal an empty window [{from_seq}, {to_seq}]: no rows"
        )
    check = verify_chain(engine, from_seq=from_seq, to_seq=to_seq)
    if not check.ok:
        raise SealIntegrityError(
            f"refusing to seal a broken chain: rows [{from_seq}, {to_seq}] diverge "
            f"at seq {check.first_divergent_seq}",
            first_divergent_seq=check.first_divergent_seq,
        )
    master_hash = compute_segment_master_hash(engine, from_seq=from_seq, to_seq=to_seq)

    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    export_path = out_dir / f"audit_seg_{segment_index}.jsonl.zst"
    sidecar_path = out_dir / f"audit_seg_{segment_index}.jsonl.zst.sha256"

    jsonl = "".join(
        json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n" for row in rows
    ).encode("utf-8")
    compressed = zstandard.ZstdCompressor(level=10).compress(jsonl)
    with _private_open(export_path, "wb") as fh:
        fh.write(compressed)

    digest = hashlib.sha256(compressed).hexdigest()
    with _private_open(sidecar_path, "w", encoding="utf-8") as fh:
        fh.write(f"{digest}  {export_path.name}\n")

    et, payload = segment_sealed(
        segment_index=segment_index,
        from_seq=from_seq,
        to_seq=to_seq,
        row_count=len(rows),
        segment_master_hash=master_hash,
        export_path=export_path.name,
    )
    # The seal event extends the same chain; its occurred_at is the max occurred_at of
    # the segment (deterministic, monotonic) so verify ordering stays consistent.
    last_occurred = int(rows[-1]["occurred_at"]) if rows else 0  # type: ignore[call-overload]
    append_event(
        engine,
        event_type=et,
        payload=payload,
        actor_type="stdio",
        actor_id="local",
        channel_alias=None,
        channel_id=None,
        occurred_at=last_occurred,
    )

    return SealResult(
        segment_index=segment_index,
        from_seq=from_seq,
        to_seq=to_seq,
        row_count=len(rows),
        segment_master_hash=master_hash,
        export_path=export_path,
        sidecar_path=sidecar_path,
    )
