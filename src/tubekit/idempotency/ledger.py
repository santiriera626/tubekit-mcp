"""Idempotency ledger: store / replay / conflict (ADR D6).

The ``upload_video`` tool requires a client ``idempotency_key``. The server
stores ``(channel_alias, idempotency_key) -> (video_sha256, result_json)`` for
24 hours. On replay with a matching ``video_sha256`` the stored result is
returned (no YouTube re-call, ``replay=True``, no new audit event); a differing
``video_sha256`` raises ``IdempotencyConflict``. Expired rows are reaped on the
WRITE path (inside ``store``'s own transaction) so a stale PK can never block a
re-store; ``gc_expired`` remains a standalone entry point for idle periods.
Never inline-on-READ, to avoid lock contention.

Service-tier: no FastMCP imports.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit import clock
from tubekit.db import transaction
from tubekit.idempotency.errors import IdempotencyConflict

# Re-exported for backward-compat: the canonical import is
# ``from tubekit.idempotency.errors import IdempotencyConflict`` (Plan 00 Seam 7);
# ``ledger`` re-exports it for internal use and Plan 04's catch site.
__all__ = [
    "IdempotencyConflict",
    "InvalidIdempotencyKey",
    "ReplayHit",
    "gc_expired",
    "lookup",
    "store",
    "validate_key",
]

KEY_MIN_LEN = 8
KEY_MAX_LEN = 128
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")

TTL_SECONDS = 24 * 60 * 60  # 24h sliding TTL from created_at


class InvalidIdempotencyKey(ValueError):
    """Raised when a key violates the D6 format (length 8..128, [A-Za-z0-9_-])."""


@dataclass(frozen=True)
class ReplayHit:
    """A replay: the stored result for a matching (key, video_sha256).

    ``video_sha256`` and ``created_at`` are carried so Plan 04's upload service
    can read ``existing.video_sha256`` and correlate the original creation time
    (Plan 00 Seam 6).
    """

    result_json: str
    video_sha256: str
    created_at: int  # unix seconds
    replay: bool = True


def validate_key(key: str) -> None:
    """Validate an idempotency key against the ADR D6 format, raise on failure."""
    if not (KEY_MIN_LEN <= len(key) <= KEY_MAX_LEN):
        raise InvalidIdempotencyKey(
            f"idempotency_key length must be {KEY_MIN_LEN}..{KEY_MAX_LEN}, got {len(key)}"
        )
    if not _KEY_RE.match(key):
        raise InvalidIdempotencyKey("idempotency_key must match [A-Za-z0-9_-]")


def lookup(
    engine: Engine,
    *,
    channel_alias: str,
    idempotency_key: str,
    video_sha256: str,
    now_unix: int | None = None,
) -> ReplayHit | None:
    """Return a ``ReplayHit`` for a matching, unexpired record, else ``None``.

    ``now_unix`` is **unix seconds**; when ``None`` it defaults to
    ``tubekit.clock.now_unix()`` (Plan 00 Seam 6). Raises ``IdempotencyConflict``
    when the stored row's ``video_sha256`` differs from ``video_sha256`` (same
    key, different file). Expired rows (``expires_at <= now_unix``) are treated as
    absent — they are reaped by ``gc_expired``, not here, to avoid write
    contention on the read path.
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    validate_key(idempotency_key)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT video_sha256, result_json, created_at, expires_at "
                "FROM idempotency_ledger "
                "WHERE channel_alias = :c AND idempotency_key = :k"
            ),
            {"c": channel_alias, "k": idempotency_key},
        ).one_or_none()
    if row is None:
        return None
    if int(row.expires_at) <= now_unix:
        return None
    if str(row.video_sha256) != video_sha256:
        raise IdempotencyConflict(
            channel_alias=channel_alias,
            idempotency_key=idempotency_key,
            stored_video_sha256=str(row.video_sha256),
            submitted_video_sha256=video_sha256,
            stored_created_at_unix=int(row.created_at),
        )
    return ReplayHit(
        result_json=str(row.result_json),
        video_sha256=str(row.video_sha256),
        created_at=int(row.created_at),
    )


def store(
    engine: Engine,
    *,
    channel_alias: str,
    idempotency_key: str,
    video_sha256: str,
    tool: str,
    result_json: str,
    now_unix: int | None = None,
) -> bool:
    """Persist a successful result for replay within the 24h TTL window.

    ``now_unix`` is **unix seconds**; when ``None`` it defaults to
    ``tubekit.clock.now_unix()`` (Plan 00 Seam 6).

    Concurrency-safe (first-writer-wins): two callers racing on the same
    ``(channel_alias, idempotency_key)`` both pass the read-path ``lookup``, but
    the second ``INSERT`` would violate the composite primary key. The statement
    uses ``ON CONFLICT (...) DO NOTHING`` so the loser is a no-op instead of a
    raw ``IntegrityError``. Returns ``True`` when this call inserted the row,
    ``False`` when a concurrent writer already persisted it (the caller should
    then replay that winner's stored result rather than its own).
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    validate_key(idempotency_key)
    with transaction(engine) as conn:
        # Reap expired rows inside the write transaction we already hold. Without
        # this, a stale PK blocked the INSERT forever: past the TTL a reused key
        # was treated as absent by lookup() but could never be re-stored, so every
        # retry re-uploaded another video. ("Never inline" in the module docstring
        # guards the READ path; this is the write path, and the table is tiny.)
        conn.execute(
            text("DELETE FROM idempotency_ledger WHERE expires_at <= :now"),
            {"now": now_unix},
        )
        result = conn.execute(
            text(
                "INSERT INTO idempotency_ledger "
                "(channel_alias, idempotency_key, video_sha256, tool, result_json, "
                " created_at, expires_at) "
                "VALUES (:c, :k, :h, :tool, :r, :created, :expires) "
                "ON CONFLICT (channel_alias, idempotency_key) DO NOTHING"
            ),
            {
                "c": channel_alias,
                "k": idempotency_key,
                "h": video_sha256,
                "tool": tool,
                "r": result_json,
                "created": now_unix,
                "expires": now_unix + TTL_SECONDS,
            },
        )
        return int(result.rowcount) == 1


def gc_expired(engine: Engine, *, now_unix: int | None = None) -> int:
    """Delete rows whose TTL has elapsed. Standalone entry point (NOT inline).

    ``now_unix`` is **unix seconds**; when ``None`` it defaults to
    ``tubekit.clock.now_unix()`` (Plan 00 Seam 6). Returns the number of rows
    deleted. In steady state ``store`` already reaps expired rows on the write
    path; this standalone entry covers long-idle deployments. Never called on
    the read path.
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    with transaction(engine) as conn:
        result = conn.execute(
            text("DELETE FROM idempotency_ledger WHERE expires_at <= :now"),
            {"now": now_unix},
        )
        return int(result.rowcount)
