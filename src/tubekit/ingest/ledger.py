"""Ingest upload ledger: issue / lookup / complete one-time upload tokens.

Each ``request_ingest_upload`` call persists one row keyed by ``token_id`` with
the sha256 of the plain token (the plain token is returned to the caller once
and never stored, mirroring ``api_tokens``, ADR D7). The HTTP PUT handler looks
the row up by plain token and decides the response from ``status``/``expires_at``
— ``lookup`` deliberately returns expired and completed records unfiltered so
the handler can distinguish 404 (unknown) from 410 (expired) and 409 (completed).

Service-tier: no FastMCP imports.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit import clock
from tubekit.db import transaction

__all__ = [
    "IngestUpload",
    "IssuedUpload",
    "count_pending_unexpired",
    "issue",
    "lookup",
    "mark_completed_if_pending",
    "token_states",
]

STATUS_PENDING = "pending"
STATUS_COMPLETED = "completed"


@dataclass(frozen=True)
class IngestUpload:
    token_id: str
    channel_alias: str
    filename: str
    size_bytes: int
    video_sha256: str
    status: str
    created_at: int  # unix seconds
    expires_at: int  # unix seconds
    completed_at: int | None


@dataclass(frozen=True)
class IssuedUpload:
    """A freshly issued upload: the plain token exists only in this value."""

    plain_token: str
    record: IngestUpload


def _hash_token(plain_token: str) -> str:
    return hashlib.sha256(plain_token.encode()).hexdigest()


def issue(
    engine: Engine,
    *,
    channel_alias: str,
    filename: str,
    size_bytes: int,
    video_sha256: str,
    ttl_seconds: int,
    now_unix: int | None = None,
) -> IssuedUpload:
    """Create a pending upload row and return it with the one-time plain token.

    ``now_unix`` is **unix seconds**; when ``None`` it defaults to
    ``tubekit.clock.now_unix()`` (Plan 00 Seam 6).
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    plain_token = f"ing_{secrets.token_urlsafe(32)}"
    token_id = f"ingu_{secrets.token_hex(8)}"
    record = IngestUpload(
        token_id=token_id,
        channel_alias=channel_alias,
        filename=filename,
        size_bytes=size_bytes,
        video_sha256=video_sha256,
        status=STATUS_PENDING,
        created_at=now_unix,
        expires_at=now_unix + ttl_seconds,
        completed_at=None,
    )
    with transaction(engine) as conn:
        conn.execute(
            text(
                "INSERT INTO ingest_uploads "
                "(token_id, sha256_token, channel_alias, filename, size_bytes, "
                " video_sha256, status, created_at, expires_at, completed_at) "
                "VALUES (:tid, :sha, :c, :f, :size, :vsha, :status, :created, "
                "        :expires, NULL)"
            ),
            {
                "tid": record.token_id,
                "sha": _hash_token(plain_token),
                "c": record.channel_alias,
                "f": record.filename,
                "size": record.size_bytes,
                "vsha": record.video_sha256,
                "status": record.status,
                "created": record.created_at,
                "expires": record.expires_at,
            },
        )
    return IssuedUpload(plain_token=plain_token, record=record)


def lookup(engine: Engine, *, plain_token: str) -> IngestUpload | None:
    """Return the upload record for ``plain_token``, or ``None`` if unknown.

    Expired/completed records are returned unfiltered — the caller maps
    ``status``/``expires_at`` to the right response.
    """
    sha = _hash_token(plain_token)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT token_id, sha256_token, channel_alias, filename, size_bytes, "
                "       video_sha256, status, created_at, expires_at, completed_at "
                "FROM ingest_uploads WHERE sha256_token = :sha"
            ),
            {"sha": sha},
        ).one_or_none()
    if row is None or not secrets.compare_digest(str(row.sha256_token), sha):
        return None
    return IngestUpload(
        token_id=str(row.token_id),
        channel_alias=str(row.channel_alias),
        filename=str(row.filename),
        size_bytes=int(row.size_bytes),
        video_sha256=str(row.video_sha256),
        status=str(row.status),
        created_at=int(row.created_at),
        expires_at=int(row.expires_at),
        completed_at=None if row.completed_at is None else int(row.completed_at),
    )


def count_pending_unexpired(engine: Engine, *, now_unix: int | None = None) -> int:
    """Count uploads that are still pending AND not yet expired.

    The disk-exhaustion guard (audit #4): each such row authorizes a PUT that can
    stage up to ``size_bytes`` on disk, so ``request_ingest_upload`` refuses to
    mint a new one past a configured cap. Completed and expired rows don't count —
    their staging is reclaimable (GC, ``services.ingest_gc``).
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    with engine.connect() as conn:
        count = conn.execute(
            text(
                "SELECT COUNT(*) FROM ingest_uploads "
                "WHERE status = :pending AND expires_at > :now"
            ),
            {"pending": STATUS_PENDING, "now": now_unix},
        ).scalar_one()
    return int(count)


def token_states(engine: Engine) -> dict[str, tuple[str, int]]:
    """Map ``token_id -> (status, expires_at)`` for every ingest upload row.

    The GC sweep (``services.ingest_gc``) uses this to decide which staged
    ``.part`` files are still resumable (pending and unexpired) vs. reclaimable
    (unknown, expired, or completed). Returns the full table — it is small (one
    row per issued upload URL) and short-lived rows are exactly what GC prunes.
    """
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT token_id, status, expires_at FROM ingest_uploads")
        ).all()
    return {str(r.token_id): (str(r.status), int(r.expires_at)) for r in rows}


def mark_completed_if_pending(
    engine: Engine, *, token_id: str, now_unix: int | None = None
) -> bool:
    """Atomically claim a pending upload, returning whether THIS caller won.

    The single-use gate: a conditional ``WHERE status = 'pending'`` makes the
    pending→completed transition atomic, so two concurrent PUTs with the same
    token cannot both consume it (the read-then-write check at the top of the
    handler is a TOCTOU race; this is the real gate). Returns ``True`` exactly
    once per token (``rowcount == 1``), ``False`` for any later caller.
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    with transaction(engine) as conn:
        result = conn.execute(
            text(
                "UPDATE ingest_uploads "
                "SET status = :status, completed_at = :now "
                "WHERE token_id = :tid AND status = :pending"
            ),
            {
                "status": STATUS_COMPLETED,
                "now": now_unix,
                "tid": token_id,
                "pending": STATUS_PENDING,
            },
        )
        return bool(result.rowcount == 1)
