"""run_list_my_videos service (ADR §3.7, D5, D8). Read-only."""

from __future__ import annotations

from typing import Any

from tubekit.models.envelope import ToolResult
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    require_page_size,
    resolve_channel,
    success_with_quota,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_TOOL = "list_my_videos"


def run_list_my_videos(
    *,
    deps: ServiceDeps,
    channel: str,
    page_size: int = 50,
    page_token: str | None = None,
    actor: tuple[str, str],
) -> ToolResult:
    # Canonical precondition order (audit #3): validate -> resolve -> OAuth -> quota.
    try:
        require_page_size(page_size)
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool=_TOOL)
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        raw = deps.youtube_for(cfg.alias).list_videos(
            page_size=page_size, page_token=page_token
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    items = [
        {
            "video_id": it["id"],
            "title": it["snippet"].get("title", ""),
            "published_at": it["snippet"].get("publishedAt", ""),
            "privacy_status": it["status"].get("privacyStatus", ""),
        }
        for it in raw.get("items", [])
    ]
    data: dict[str, Any] = {"items": items, "next_page_token": raw.get("nextPageToken")}
    return success_with_quota(data, outcome)
