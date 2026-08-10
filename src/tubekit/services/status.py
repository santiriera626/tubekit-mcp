"""run_get_video_status service (ADR §3.5, D5, D8). Read-only: no audit event."""

from __future__ import annotations

from typing import Any

from tubekit.models.envelope import ToolResult
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    resolve_channel,
    success_with_quota,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_TOOL = "get_video_status"


def run_get_video_status(
    *,
    deps: ServiceDeps,
    channel: str,
    video_id: str,
    actor: tuple[str, str],
) -> ToolResult:
    # Canonical precondition order (audit #3): resolve -> OAuth -> quota.
    try:
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool=_TOOL)
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        status = deps.youtube_for(cfg.alias).get_video_status(video_id=video_id)
    except UpstreamError as exc:
        return to_tool_error(exc)

    data: dict[str, Any] = {
        "upload_status": status.get("uploadStatus", ""),
        "processing_status": status.get("processingStatus", ""),
        "privacy_status": status.get("privacyStatus", ""),
        "license": status.get("license", ""),
    }
    return success_with_quota(data, outcome)
