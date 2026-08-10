"""Composable service preconditions in canonical order (audit #3/#14, 2026-06-15).

Every metered service runs the SAME ordered preconditions before doing work:

    cfg     = resolve_channel(deps, channel)        # -> ValidationError
    oauth_preflight(deps, cfg, live_probe=...)       # -> ChannelOAuthExpired
    outcome = charge_quota(deps, cfg, tool=...)      # -> QuotaExceeded

The order is load-bearing: the OAuth liveness check MUST precede the quota
decrement so a dead grant never burns quota (audit finding #3). Centralizing the
blocks here — rather than copy-pasting them across the six services — is what
keeps the invariant from drifting again (audit finding #14, the root cause that
let #3 reach 4/6 services).

Each helper raises a domain exception; callers map it once via
``services.errors.to_tool_error``. The helpers are side-effect-free beyond the
quota decrement, so they compose into any service in this fixed order.

The success side of that shape lives here too: ``success_with_quota`` closes a
metered service the same way for everyone (Seam 12).
"""

from __future__ import annotations

import os.path
from typing import Any, Literal

import structlog

from tubekit.audit.events import ingest_file_purged
from tubekit.audit.log import append_event
from tubekit.models.cfg import ChannelConfig
from tubekit.models.envelope import ToolResultSuccess
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.buckets import bucket_key
from tubekit.ratelimit.costs import cost_for_tool
from tubekit.ratelimit.ledger import (
    DecrementOutcome,
    check_and_decrement,
    ensure_bucket,
)
from tubekit.services._media import purge_ingest_file
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError

_log = structlog.get_logger("tubekit.services")

# The Analytics API has its own fixed daily budget, unrelated to the per-channel
# Data-v3 quota. Four services carried their own private copy of this number.
ANALYTICS_QUOTA_PER_DAY = 50000


def resolve_channel(deps: ServiceDeps, channel: str) -> ChannelConfig:
    """Resolve a channel alias to its config, or raise ValidationError.

    The registry raises ``UnknownChannel`` (and possibly other lookup errors) for
    a bad alias; they all surface to the caller as a single VALIDATION_ERROR
    carrying the offending alias.
    """
    try:
        return deps.registry.resolve(channel)
    except Exception as exc:  # UnknownChannel etc.
        raise ValidationError(str(exc), details={"channel": channel}) from exc


def oauth_preflight(
    deps: ServiceDeps, cfg: ChannelConfig, *, live_probe: bool = False
) -> None:
    """Fail with ``ChannelOAuthExpired`` if the channel's OAuth grant is not live.

    Always treats a *missing* stored credential as expiry. When ``live_probe`` is
    set (``upload_video``, which risks a 1600-unit charge), it additionally
    refreshes the grant against Google's OAuth token endpoint via
    ``credentials_for`` — the same zero-quota probe ``check_oauth`` uses — so a
    stored-but-dead grant is caught before any quota is spent. Read tools leave
    ``live_probe`` off: a 1-unit charge does not justify a refresh round-trip, and
    the upstream Data call refreshes the grant itself.
    """
    if deps.token_store.get(cfg.alias) is None:
        raise ChannelOAuthExpired(
            channel_alias=cfg.alias,
            token_fp="",
            last_refresh_attempt_at=0,
            upstream_error_message="no stored credential",
        )
    if live_probe:
        deps.credentials_for(cfg.alias)  # raises ChannelOAuthExpired when dead


def charge_quota(
    deps: ServiceDeps,
    cfg: ChannelConfig,
    *,
    tool: str,
    api: Literal["data", "analytics"] = "data",
    quota_per_day: int | None = None,
) -> DecrementOutcome:
    """Seed the bucket then atomically decrement this tool's quota cost (D5).

    Raises ``QuotaExceeded`` when the bucket is empty. ``quota_per_day`` defaults
    to the channel's Data-API budget, or to ``ANALYTICS_QUOTA_PER_DAY`` on the
    analytics bucket, which has its own fixed size; pass it explicitly only to
    override that.
    """
    engine = deps.engine
    bkey = bucket_key(cfg, api=api)
    if quota_per_day is None:
        quota_per_day = (
            ANALYTICS_QUOTA_PER_DAY if api == "analytics" else cfg.quota_per_day
        )
    ensure_bucket(engine, bucket_key=bkey, quota_per_day=quota_per_day)
    actor_type, actor_id = deps.actor
    return check_and_decrement(
        engine,
        bucket_key=bkey,
        channel_alias=cfg.alias,
        tool=tool,
        units=cost_for_tool(tool),
        actor_type=actor_type,
        actor_id=actor_id,
        channel_id=cfg.channel_id,
    )


def require_page_size(value: int, *, maximum: int = 50) -> None:
    """Reject an out-of-range ``page_size`` before anything is charged for it.

    The same bound was being enforced three different ways: inside a service
    (``comments``), inside the tool wrapper (``list_my_videos``, one layer above
    where every other precondition lives) and not at all (``playlists``, which
    therefore spent a quota unit to have YouTube return a 400 that reached the
    caller dressed as ``upstream_error``). Callers run it as their FIRST
    precondition, before ``charge_quota``.

    The message and ``details`` are the ones ``list_comments`` already returns;
    they are part of that tool's public error payload, not free-form text.
    """
    if not 1 <= value <= maximum:
        raise ValidationError(
            f"page_size must be between 1 and {maximum}",
            details={"field": "page_size", "value": value},
        )


def success_with_quota(
    data: dict[str, Any],
    outcome: DecrementOutcome | None,
    *,
    warning: dict[str, Any] | None = None,
) -> ToolResultSuccess:
    """Close a metered service: lift the quota soft-warning onto ``data`` (Seam 12).

    Every metered service ended with the same three lines — test the outcome for
    a warning, stash it under ``_quota_warning``, wrap in ``ToolResultSuccess``.
    That is the tail of the shape whose head this module already owns, and the
    same copy-paste that audit finding #14 blamed for letting the precondition
    order drift; the key is a seam contract (``tools/_context.run_tool`` pops it
    back off into the envelope's own field), so a rename in one of ten copies
    would have silently dropped the warning for that tool alone.

    ``data`` is mutated in place before being handed to the envelope, which
    validates it into its own copy — a caller still holding the dict sees the
    warning, but not the same object. Pass ``warning`` to override the
    outcome's own — ``portfolio_report`` charges quota once per
    channel and surfaces the most urgent of several, so it has no single
    ``DecrementOutcome`` to read and passes ``None`` as the outcome.
    """
    effective = warning if warning is not None else (
        outcome.quota_warning if outcome is not None else None
    )
    if effective is not None:
        data["_quota_warning"] = effective
    return ToolResultSuccess(data=data)


def purge_ingest_source(
    deps: ServiceDeps,
    cfg: ChannelConfig,
    *,
    path: str,
    tool: str,
    actor: tuple[str, str],
) -> bool:
    """Reclaim a confirmed upload's staging file and audit the outcome.

    Called only on the success path, *after* the upstream call returned and the
    result was persisted: from that point YouTube holds the canonical copy and
    the local master is dead weight. Age-based GC alone kept multi-GB files for
    the full retention window and filled the VPS disk.

    Never raises — the upload has already succeeded, so neither a disk problem
    nor a failing audit insert may turn it into an error envelope. That covers
    the audit write too, not just the unlink: by this point the file is already
    gone, and an exception here would be the worst of both worlds, because the
    client's retry cannot even replay (``run_upload`` hashes ``video_path``
    before the idempotency lookup, so it fails on ENOENT). A lost purge event is
    logged and dropped instead.

    Every outcome (including skips and failures) is audited: a purge that
    silently does nothing is exactly how the drop zone filled up unnoticed.
    """
    outcome = purge_ingest_file(
        deps.ingest_dir, path, enabled=deps.ingest_purge_after_upload
    )
    actor_type, actor_id = actor
    event_type, payload = ingest_file_purged(
        filename=os.path.basename(path),
        purged=outcome.purged,
        reason=outcome.reason,
        freed_bytes=outcome.freed_bytes,
        tool=tool,
    )
    try:
        append_event(
            deps.engine,
            event_type=event_type,
            channel_alias=cfg.alias,
            channel_id=cfg.channel_id,
            actor_type=actor_type,
            actor_id=actor_id,
            payload=payload,
        )
    except Exception:
        # A busy/locked SQLite write must not undo an already-successful upload.
        _log.warning(
            "ingest_purge_audit_failed",
            tool=tool,
            channel_alias=cfg.alias,
            purged=outcome.purged,
            reason=outcome.reason,
            exc_info=True,
        )
    return outcome.purged
