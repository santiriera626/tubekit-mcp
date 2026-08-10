"""Atomic quota ledger (ADR D5).

The read-check-charge of a physical bucket happens inside a single
``BEGIN IMMEDIATE`` transaction (``tubekit.db.transaction``), so two concurrent
uploads cannot both pass when only one fits. Lazy LA-midnight reset zeroes the
bucket on the first request of a new America/Los_Angeles day and appends a
``quota.reset`` ledger row — no cron, no scheduler.

On exhaustion a ``QuotaExceeded`` is raised carrying the ADR D5 payload, and a
``rate_limit.quota_exceeded`` audit event is appended (ADR D3). The audit event
is written in its own short transaction so it survives even though the
charge-free check transaction is rolled back by the raise; any lazy-reset
mutation is committed first so a new-day reset is never lost.

Service-tier: no FastMCP imports. The thin tool wrapper (plan 04) catches
``QuotaExceeded`` and maps ``.payload`` onto a ``ToolError`` with
``ErrorCode.QUOTA_EXCEEDED``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import NoResultFound

from tubekit import clock
from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.db import transaction
from tubekit.ratelimit.buckets import la_date_for_unix, next_la_midnight_unix
from tubekit.ratelimit.errors import QuotaExceeded

# Re-exported for backward-compat: the canonical import is
# ``from tubekit.ratelimit.errors import QuotaExceeded`` (Plan 00 Seam 4), but
# existing internal use and Plan 04 may import it from ``ledger``.
__all__ = [
    "DecrementOutcome",
    "QuotaExceeded",
    "check_and_decrement",
    "ensure_bucket",
]

SOFT_WARNING_THRESHOLD = 2000

_log = structlog.get_logger()


@dataclass(frozen=True)
class DecrementOutcome:
    """Result of a successful (allowed) decrement."""

    allowed: bool
    units_remaining: int
    quota_warning: dict[str, Any] | None


def ensure_bucket(engine: Engine, *, bucket_key: str, quota_per_day: int) -> None:
    """Idempotently seed a ``quota_buckets`` row (Plan 00 Seam 3).

    Because ``check_and_decrement`` no longer takes ``quota_per_day`` (the bucket
    row is the source of truth, D5), the row must exist before the first
    decrement. Services call this once with ``channel.quota_per_day``.

    The configured limit FOLLOWS the config: on an existing row the statement
    updates ``quota_per_day`` (a granted quota extension must reach the bucket —
    with DO NOTHING it froze at whatever the first channel to touch the bucket
    declared, silently). It never overwrites a running ``units_used`` or the
    reset date. Channels sharing a GCP project should configure the same limit;
    a change is logged so divergent configs flip-flopping the limit are visible.
    """
    with transaction(engine) as conn:
        existing = conn.execute(
            text("SELECT quota_per_day FROM quota_buckets WHERE bucket_key = :k"),
            {"k": bucket_key},
        ).scalar()
        if existing is None:
            conn.execute(
                text(
                    "INSERT INTO quota_buckets "
                    "(bucket_key, quota_per_day, units_used, last_reset_at_la_date) "
                    "VALUES (:k, :q, 0, :d) "
                    "ON CONFLICT(bucket_key) DO NOTHING"
                ),
                {
                    "k": bucket_key,
                    "q": quota_per_day,
                    "d": la_date_for_unix(clock.now_unix()),
                },
            )
        elif int(existing) != quota_per_day:
            conn.execute(
                text(
                    "UPDATE quota_buckets SET quota_per_day = :q WHERE bucket_key = :k"
                ),
                {"q": quota_per_day, "k": bucket_key},
            )
            _log.warning(
                "quota_bucket_limit_updated",
                bucket_key=bucket_key,
                old_quota_per_day=int(existing),
                new_quota_per_day=quota_per_day,
            )


def check_and_decrement(
    engine: Engine,
    *,
    bucket_key: str,
    channel_alias: str,
    tool: str,
    units: int,
    now_unix: int | None = None,
    channels_sharing_bucket: list[str] | None = None,
    actor_type: str = "stdio",
    actor_id: str = "local",
    channel_id: str | None = None,
) -> DecrementOutcome:
    """Atomically charge ``units`` to ``bucket_key`` or raise ``QuotaExceeded``.

    ``now_unix`` is **unix seconds**; when ``None`` it defaults to
    ``tubekit.clock.now_unix()`` (Plan 00 Seam 3). ``quota_per_day`` is **not** a
    parameter — it is read from the ``quota_buckets`` row (seed via
    ``ensure_bucket`` first). All reads and the charge happen inside one
    BEGIN IMMEDIATE transaction. On a new LA day the bucket is zeroed and a
    ``quota.reset`` ledger row is appended before the charge. On exhaustion no
    charge is written; the lazy-reset (if any) is committed, the
    ``rate_limit.quota_exceeded`` audit event is written in its own transaction,
    then ``QuotaExceeded`` is raised.

    ``actor_type``/``actor_id``/``channel_id`` only attribute that audit row.
    They default to the stdio-local caller so direct callers and the existing
    ledger tests keep their current behaviour; ``charge_quota`` forwards the
    real request principal, without which a throttle in the sealed chain could
    not be traced back to who triggered it.
    """
    if now_unix is None:
        now_unix = clock.now_unix()
    with transaction(engine) as conn:
        try:
            row = conn.execute(
                text(
                    "SELECT quota_per_day, units_used, last_reset_at_la_date "
                    "FROM quota_buckets WHERE bucket_key = :k"
                ),
                {"k": bucket_key},
            ).one()
        except NoResultFound:
            raise RuntimeError(
                f"quota bucket {bucket_key!r} is not seeded — call ensure_bucket() "
                "before check_and_decrement() (charge_quota does this; a new call "
                "site must too)"
            ) from None
        quota_per_day = int(row.quota_per_day)
        units_used = int(row.units_used)
        last_reset = str(row.last_reset_at_la_date)

        today_la = la_date_for_unix(now_unix)
        if today_la != last_reset:
            # Lazy reset: zero the bucket and append a quota.reset ledger row.
            units_used = 0
            conn.execute(
                text(
                    "UPDATE quota_buckets SET units_used = 0, "
                    "last_reset_at_la_date = :d WHERE bucket_key = :k"
                ),
                {"d": today_la, "k": bucket_key},
            )
            conn.execute(
                text(
                    "INSERT INTO quota_ledger "
                    "(occurred_at, bucket_key, channel_alias, tool, units, units_remaining) "
                    "VALUES (:t, :k, :c, 'quota.reset', :u, :rem)"
                ),
                {
                    "t": now_unix,
                    "k": bucket_key,
                    "c": channel_alias,
                    "u": -quota_per_day,
                    "rem": quota_per_day,
                },
            )

        units_remaining = quota_per_day - units_used
        reset_at_unix = next_la_midnight_unix(now_unix)

        if units > units_remaining:
            exc = QuotaExceeded(
                bucket_key=bucket_key,
                channels_sharing_bucket=channels_sharing_bucket or [channel_alias],
                units_required=units,
                units_remaining=units_remaining,
                quota_per_day=quota_per_day,
                reset_at_unix=reset_at_unix,
                retry_after_seconds=max(0, reset_at_unix - now_unix),
                suggestion=(
                    "Try a channel on a different gcp_project, or wait until the "
                    "America/Los_Angeles midnight reset."
                ),
            )
            # Commit the lazy-reset mutation (if any); a new-day reset must not
            # be lost just because this particular request cannot be funded.
            conn.commit()
            # Plan 00 Seam 1: append_event is Engine-first and opens its own
            # transaction; occurred_at is unix NANOSECONDS (the one seconds->
            # nanoseconds conversion site in the codebase). Use the EventType enum.
            append_event(
                engine,
                event_type=EventType.RATE_LIMIT_QUOTA_EXCEEDED,
                payload={
                    "bucket_key": bucket_key,
                    "tool": tool,
                    "units_required": units,
                    "units_remaining": units_remaining,
                    "quota_per_day": quota_per_day,
                },
                channel_alias=channel_alias,
                channel_id=channel_id,
                actor_type=actor_type,
                actor_id=actor_id,
                occurred_at=now_unix * 1_000_000_000,
            )
            raise exc

        new_used = units_used + units
        new_remaining = quota_per_day - new_used
        conn.execute(
            text("UPDATE quota_buckets SET units_used = :u WHERE bucket_key = :k"),
            {"u": new_used, "k": bucket_key},
        )
        conn.execute(
            text(
                "INSERT INTO quota_ledger "
                "(occurred_at, bucket_key, channel_alias, tool, units, units_remaining) "
                "VALUES (:t, :k, :c, :tool, :u, :rem)"
            ),
            {
                "t": now_unix,
                "k": bucket_key,
                "c": channel_alias,
                "tool": tool,
                "u": units,
                "rem": new_remaining,
            },
        )

        warning: dict[str, Any] | None = None
        if new_remaining < SOFT_WARNING_THRESHOLD:
            warning = {"remaining": new_remaining, "reset_at_unix": reset_at_unix}

        return DecrementOutcome(
            allowed=True, units_remaining=new_remaining, quota_warning=warning
        )
