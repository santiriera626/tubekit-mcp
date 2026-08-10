"""Hash-chain verification (ADR D3).

``verify_chain`` recomputes every row's hash from its stored components and checks:
  1. the ``prev_hash`` links to the predecessor's ``row_hash`` (chain linkage), and
  2. the stored ``row_hash`` equals the recomputed hash (per-row integrity).

The first row that fails either check is the divergence point. This detects both
DB-level tampering (also blocked by RAISE triggers) and file-level tampering of
``state.db`` (which the triggers cannot prevent) — the ADR's defense in depth.

Segment short-circuit (``trust_seals=True``): for each ``audit.segment_sealed`` event,
its ``[from_seq, to_seq]`` window is re-summarized into a master hash and compared
against the event's stored ``segment_master_hash``. If they match, the window is
trusted and not walked row-by-row; if they differ, the seal event's ``seq`` is the
reported divergence point. Only the live tail (rows beyond the last seal) is always
re-hashed in full.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import EventType
from tubekit.audit.log import GENESIS_PREV_HASH, compute_row_hash
from tubekit.audit.seal import compute_segment_master_hash


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    rows_checked: int
    first_divergent_seq: int | None
    last_seq: int | None


def _sealed_windows(engine: Engine) -> dict[int, tuple[int, int, str]]:
    """Map each seal event's seq -> (from_seq, to_seq, segment_master_hash)."""
    out: dict[int, tuple[int, int, str]] = {}
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT seq, payload_json FROM audit_events "
                "WHERE event_type = :et ORDER BY seq"
            ),
            {"et": EventType.SEGMENT_SEALED.value},
        )
        for r in rows:
            payload = json.loads(r.payload_json)
            out[int(r.seq)] = (
                int(payload["from_seq"]),
                int(payload["to_seq"]),
                str(payload["segment_master_hash"]),
            )
    return out


def verify_chain(
    engine: Engine,
    *,
    from_seq: int | None = None,
    to_seq: int | None = None,
    trust_seals: bool = False,
) -> VerifyResult:
    """Walk the chain and return a :class:`VerifyResult`.

    ``from_seq`` / ``to_seq`` bound the inclusive window. ``trust_seals`` enables the
    segment short-circuit described in the module docstring.
    """
    # When trusting seals, find the highest sealed to_seq and skip walking those rows
    # individually (we instead verify the segment master hash).
    trusted_through = 0
    if trust_seals:
        for seal_seq, (f, t, master) in _sealed_windows(engine).items():
            if compute_segment_master_hash(engine, from_seq=f, to_seq=t) != master:
                # The sealed segment was altered; the seal event is the divergence.
                return VerifyResult(
                    ok=False, rows_checked=0, first_divergent_seq=seal_seq, last_seq=None
                )
            trusted_through = max(trusted_through, t)

    clauses = []
    params: dict[str, int] = {}
    if from_seq is not None:
        clauses.append("seq >= :from_seq")
        params["from_seq"] = from_seq
    if to_seq is not None:
        clauses.append("seq <= :to_seq")
        params["to_seq"] = to_seq
    if trust_seals and trusted_through:
        clauses.append("seq > :trusted_through")
        params["trusted_through"] = trusted_through
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""

    rows_checked = 0
    last_seq: int | None = None
    prev_row_hash: str | None = None

    if trust_seals and trusted_through and (from_seq is None or from_seq <= trusted_through + 1):
        # Seed the anchor with the last sealed row's hash: the first live row must
        # LINK to the sealed segment, or an attacker rewrites the whole unsealed
        # tail as a self-consistent chain and --trust-seals reports OK. (Skipped
        # when an explicit from_seq starts the walk beyond the seam — that is the
        # documented windowed-start trust anchor, not the seal boundary.)
        with engine.connect() as conn:
            seam_hash = conn.execute(
                text("SELECT row_hash FROM audit_events WHERE seq = :t"),
                {"t": trusted_through},
            ).scalar()
        if seam_hash is None:
            return VerifyResult(
                ok=False, rows_checked=0,
                first_divergent_seq=trusted_through, last_seq=None,
            )
        prev_row_hash = str(seam_hash)

    with engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT seq, occurred_at, event_type, actor_type, actor_id, "
                "channel_alias, channel_id, payload_json, prev_hash, row_hash "
                f"FROM audit_events{where} ORDER BY seq"
            ),
            params,
        )
        for r in result:
            seq = int(r.seq)
            # Determine the expected predecessor hash.
            if prev_row_hash is None:
                # First row of this walk. If it is the true genesis (seq == 1) it must
                # carry GENESIS_PREV_HASH; otherwise we accept its stored prev_hash as
                # the trust anchor (sealed boundary or windowed start).
                if seq == 1 and str(r.prev_hash) != GENESIS_PREV_HASH:
                    return VerifyResult(
                        ok=False, rows_checked=rows_checked,
                        first_divergent_seq=seq, last_seq=last_seq,
                    )
            elif str(r.prev_hash) != prev_row_hash:
                return VerifyResult(
                    ok=False, rows_checked=rows_checked,
                    first_divergent_seq=seq, last_seq=last_seq,
                )

            recomputed = compute_row_hash(
                prev_hash=str(r.prev_hash),
                seq=seq,
                occurred_at=int(r.occurred_at),
                event_type=str(r.event_type),
                actor_type=str(r.actor_type),
                actor_id=str(r.actor_id),
                channel_alias=None if r.channel_alias is None else str(r.channel_alias),
                channel_id=None if r.channel_id is None else str(r.channel_id),
                canonical=str(r.payload_json),
            )
            if recomputed != str(r.row_hash):
                return VerifyResult(
                    ok=False, rows_checked=rows_checked,
                    first_divergent_seq=seq, last_seq=last_seq,
                )

            prev_row_hash = str(r.row_hash)
            last_seq = seq
            rows_checked += 1

    if rows_checked == 0:
        # Nothing was walked. On a genuinely empty table that is a true "nothing
        # to verify"; but when the table HAS rows and a window or a set of seals
        # excluded every one of them, reporting OK is a failure wearing the shape
        # of a success — it printed "OK ... 0 row(s) checked" and exited 0.
        with engine.connect() as conn:
            table_is_empty = (
                conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one() == 0
            )
        return VerifyResult(
            ok=table_is_empty, rows_checked=0, first_divergent_seq=None, last_seq=None
        )
    return VerifyResult(
        ok=True, rows_checked=rows_checked, first_divergent_seq=None, last_seq=last_seq
    )
