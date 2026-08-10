"""API-token issuance, hashing, scope and lifecycle (ADR D7).

Only ``sha256(plain)`` is persisted. The plain token is shown exactly once at
issuance (``tk_`` prefix is a leak canary). Authentication hashes the incoming
token and compares constant-time after lookup.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.engine import Engine

from tubekit.db import transaction
from tubekit.models.cfg import TokenScope

_TOKEN_PREFIX = "tk_"

_SELECT_COLS = (
    "token_id, name, description, sha256_token, allowed_channels, allowed_tools, "
    "rate_limit_per_min, rate_limit_per_day, created_at, expires_at, last_used_at, "
    "revoked_at, revoked_reason"
)


def _new_token_id() -> str:
    """Short, sortable, URL-safe id used in audit/telemetry (never the secret)."""
    return base64.b32encode(secrets.token_bytes(10)).decode("ascii").rstrip("=").lower()


def _new_plain_token() -> str:
    return _TOKEN_PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode(
        "ascii"
    ).rstrip("=")


def hash_token(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IssuedToken:
    """Returned by :func:`issue_token`; carries the plain token shown once."""

    token_id: str
    plain: str
    scope: TokenScope


@dataclass(frozen=True)
class TokenRecord:
    """Metadata-only view of a stored token (never the plain)."""

    token_id: str
    name: str
    description: str | None
    sha256_token: str
    scope: TokenScope
    rate_limit_per_min: int | None
    rate_limit_per_day: int | None
    created_at: int
    expires_at: int | None
    last_used_at: int | None
    revoked_at: int | None
    revoked_reason: str | None


def issue_token(
    engine: Engine,
    *,
    name: str,
    allowed_channels: list[str],
    allowed_tools: list[str],
    description: str | None = None,
    rate_limit_per_min: int | None = None,
    rate_limit_per_day: int | None = None,
    expires_at: int | None = None,
) -> IssuedToken:
    token_id = _new_token_id()
    plain = _new_plain_token()
    scope = TokenScope(allowed_channels=allowed_channels, allowed_tools=allowed_tools)
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO api_tokens
                    (token_id, name, description, sha256_token, allowed_channels,
                     allowed_tools, rate_limit_per_min, rate_limit_per_day,
                     created_at, expires_at)
                VALUES (:tid, :n, :d, :h, :ac, :at, :rpm, :rpd, :now, :exp)
                """
            ),
            {
                "tid": token_id,
                "n": name,
                "d": description,
                "h": hash_token(plain),
                "ac": json.dumps(allowed_channels),
                "at": json.dumps(allowed_tools),
                "rpm": rate_limit_per_min,
                "rpd": rate_limit_per_day,
                "now": int(time.time()),
                "exp": expires_at,
            },
        )
    return IssuedToken(token_id=token_id, plain=plain, scope=scope)


def _row_to_record(row: Row[Any]) -> TokenRecord:
    return TokenRecord(
        token_id=row[0],
        name=row[1],
        description=row[2],
        sha256_token=row[3],
        scope=TokenScope(allowed_channels=json.loads(row[4]), allowed_tools=json.loads(row[5])),
        rate_limit_per_min=row[6],
        rate_limit_per_day=row[7],
        created_at=row[8],
        expires_at=row[9],
        last_used_at=row[10],
        revoked_at=row[11],
        revoked_reason=row[12],
    )


def list_tokens(engine: Engine) -> list[TokenRecord]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(f"SELECT {_SELECT_COLS} FROM api_tokens ORDER BY created_at")
        ).all()
    return [_row_to_record(r) for r in rows]


def show_token(engine: Engine, token_id: str) -> TokenRecord | None:
    with engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT {_SELECT_COLS} FROM api_tokens WHERE token_id = :tid"),
            {"tid": token_id},
        ).one_or_none()
    return _row_to_record(row) if row is not None else None


def authenticate(engine: Engine, plain: str) -> TokenRecord | None:
    """Return the active token record for ``plain`` or ``None``.

    Rejects unknown, revoked, and expired tokens. Updates ``last_used_at`` on
    success. The lookup is by hash; a constant-time compare guards the result.
    """
    token_hash = hash_token(plain)
    with engine.connect() as conn:
        row = conn.execute(
            text(f"SELECT {_SELECT_COLS} FROM api_tokens WHERE sha256_token = :h"),
            {"h": token_hash},
        ).one_or_none()
    if row is None:
        return None
    record = _row_to_record(row)
    if not secrets.compare_digest(record.sha256_token, token_hash):
        return None
    if record.revoked_at is not None:
        return None
    if record.expires_at is not None and record.expires_at <= int(time.time()):
        return None
    with transaction(engine) as conn:
        conn.execute(
            text("UPDATE api_tokens SET last_used_at = :now WHERE token_id = :tid"),
            {"now": int(time.time()), "tid": record.token_id},
        )
    return record


def revoke_token(engine: Engine, token_id: str, *, reason: str) -> bool:
    """Revoke ``token_id``; return True if THIS call is what revoked it.

    False means the UPDATE matched nothing — either the id does not exist or the
    token was already revoked; callers tell those apart with ``show_token``. The
    rowcount used to be discarded, so a mistyped id reported success while the
    real token stayed live. Revocation is what you run during a leak, and the
    one thing it must never do is say "done" when it did nothing.
    """
    with transaction(engine) as conn:
        result = conn.execute(
            text(
                "UPDATE api_tokens SET revoked_at = :now, revoked_reason = :r "
                "WHERE token_id = :tid AND revoked_at IS NULL"
            ),
            {"now": int(time.time()), "r": reason, "tid": token_id},
        )
        return int(result.rowcount) > 0


def rotate_token(engine: Engine, token_id: str) -> IssuedToken:
    """Revoke ``token_id`` and issue a fresh token with the same scope."""
    record = show_token(engine, token_id)
    if record is None:
        raise KeyError(token_id)
    revoke_token(engine, token_id, reason="rotated")
    return issue_token(
        engine,
        name=record.name,
        allowed_channels=record.scope.allowed_channels,
        allowed_tools=record.scope.allowed_tools,
        description=record.description,
        rate_limit_per_min=record.rate_limit_per_min,
        rate_limit_per_day=record.rate_limit_per_day,
        expires_at=record.expires_at,
    )
