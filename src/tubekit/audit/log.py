"""Hash-chained append-only audit log writer (ADR D3).

The canonical-JSON recipe and the ``row_hash`` formula are defined HERE and imported
by ``verify`` and ``seal``. There is intentionally exactly one copy of the hash
construction in the codebase.

Hash construction (ADR D3):

    canonical   = json.dumps(payload, sort_keys=True, separators=(',', ':'))
    attribution = json.dumps(
        {actor_type, actor_id, channel_alias, channel_id}, sort_keys=True, separators=(',', ':')
    )
    row_hash    = sha256(
        f"{prev_hash}|{seq}|{occurred_at}|{event_type}|{attribution}|{canonical}"
    )

The attribution columns are bound into the hash (not just persisted) so that
file-level re-attribution of a recorded action — changing *who* or *which channel* —
is detected by ``verify_chain`` (the non-repudiation guarantee; audit finding #2,
2026-06-15). Genesis row uses ``prev_hash = "0" * 64`` (``GENESIS_PREV_HASH``).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit import clock
from tubekit.db import transaction

GENESIS_PREV_HASH = "0" * 64
"""prev_hash of the first (genesis) row of the chain (ADR D3)."""


@dataclass(frozen=True)
class AuditRow:
    """The persisted shape of an appended audit row (the columns that matter)."""

    seq: int
    occurred_at: int
    event_type: str
    channel_alias: str | None
    channel_id: str | None
    actor_type: str
    actor_id: str
    payload_json: str
    prev_hash: str
    row_hash: str


def canonical_json(payload: dict[str, Any]) -> str:
    """Serialize ``payload`` deterministically (sorted keys, compact separators).

    Mandatory for reproducible hashing (ADR D3). ``ensure_ascii`` is left at its
    default True so the byte representation is stable across locales.
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def compute_row_hash(
    *,
    prev_hash: str,
    seq: int,
    occurred_at: int,
    event_type: str,
    actor_type: str,
    actor_id: str,
    channel_alias: str | None,
    channel_id: str | None,
    canonical: str,
) -> str:
    """Recompute the row hash from its components. Pure; used by append and verify.

    The hashed material binds the chain-linkage fields, the attribution columns
    (``actor_type``/``actor_id``/``channel_alias``/``channel_id``) and the canonical
    payload. Folding attribution into the hash — rather than only persisting it — is what
    makes re-attribution of a recorded action detectable by ``verify_chain``
    (ADR D3 non-repudiation; audit finding #2, 2026-06-15). Attribution is serialized via
    ``canonical_json`` so ``None`` (JSON ``null``) is unambiguously distinct from the
    literal string ``"null"``.
    """
    attribution = canonical_json(
        {
            "actor_type": actor_type,
            "actor_id": actor_id,
            "channel_alias": channel_alias,
            "channel_id": channel_id,
        }
    )
    material = f"{prev_hash}|{seq}|{occurred_at}|{event_type}|{attribution}|{canonical}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def append_event(
    engine: Engine,
    *,
    event_type: str,
    payload: dict[str, Any],
    actor_type: str = "stdio",
    actor_id: str = "local",
    channel_alias: str | None = None,
    channel_id: str | None = None,
    occurred_at: int | None = None,
) -> AuditRow:
    """Append one event to the hash chain. O(1): one tail SELECT + one INSERT.

    This is the **only** audit-append surface (Plan 00 Seam 1): an ``Engine``-first
    module function. There is no ``AuditLog`` class.

    ``occurred_at`` is unix **nanoseconds** (ADR D3); when ``None`` it defaults to
    ``tubekit.clock.now_nanos()`` so production callers may omit it and tests inject an
    explicit value. ``actor_type`` defaults to ``"stdio"`` and ``actor_id`` to
    ``"local"`` so terse system events stay terse; the canonical ``actor_type`` domain
    is ``'stdio' | 'http_token' | 'system'`` (contract item 11). ``channel_alias`` /
    ``channel_id`` default to ``None`` for non-channel system events.

    The whole operation runs inside a single ``BEGIN IMMEDIATE`` transaction (Plan 01
    ``transaction`` helper) so two concurrent appends cannot interleave and fork the
    chain — the writer lock serializes them, and the next writer reads the
    just-committed tail.

    NOTE: ``payload`` must already be secret-free; that invariant is owned by the
    builders in ``audit.events`` and asserted by ``test_secret_leak``.
    """
    if occurred_at is None:
        occurred_at = clock.now_nanos()
    canonical = canonical_json(payload)
    event_type_str = str(event_type)

    with transaction(engine) as conn:
        tail = conn.execute(
            text("SELECT seq, row_hash FROM audit_events ORDER BY seq DESC LIMIT 1")
        ).first()
        prev_hash = GENESIS_PREV_HASH if tail is None else str(tail.row_hash)
        next_seq = 1 if tail is None else int(tail.seq) + 1

        row_hash = compute_row_hash(
            prev_hash=prev_hash,
            seq=next_seq,
            occurred_at=occurred_at,
            event_type=event_type_str,
            actor_type=actor_type,
            actor_id=actor_id,
            channel_alias=channel_alias,
            channel_id=channel_id,
            canonical=canonical,
        )
        conn.execute(
            text(
                "INSERT INTO audit_events "
                "(seq, occurred_at, event_type, channel_alias, channel_id, "
                " actor_type, actor_id, payload_json, prev_hash, row_hash) "
                "VALUES (:seq, :occurred_at, :event_type, :channel_alias, :channel_id, "
                " :actor_type, :actor_id, :payload_json, :prev_hash, :row_hash)"
            ),
            {
                "seq": next_seq,
                "occurred_at": occurred_at,
                "event_type": event_type_str,
                "channel_alias": channel_alias,
                "channel_id": channel_id,
                "actor_type": actor_type,
                "actor_id": actor_id,
                "payload_json": canonical,
                "prev_hash": prev_hash,
                "row_hash": row_hash,
            },
        )

    return AuditRow(
        seq=next_seq,
        occurred_at=occurred_at,
        event_type=event_type_str,
        channel_alias=channel_alias,
        channel_id=channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload_json=canonical,
        prev_hash=prev_hash,
        row_hash=row_hash,
    )
