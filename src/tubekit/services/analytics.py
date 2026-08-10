"""run_get_analytics service (ADR §3.6, D5 analytics bucket, D8). Read-only."""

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

_TOOL = "get_analytics"


def run_get_analytics(
    *,
    deps: ServiceDeps,
    channel: str,
    metrics: list[str],
    dimensions: list[str],
    start_date: str,
    end_date: str,
    actor: tuple[str, str],
) -> ToolResult:
    # Canonical precondition order (audit #3): resolve -> OAuth -> quota. The
    # analytics bucket is separate from the Data-API bucket and has its own size.
    try:
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(
            deps, cfg, tool=_TOOL, api="analytics"
        )
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        out = deps.analytics_for(cfg.alias).query(
            channel_id=cfg.channel_id,
            metrics=metrics,
            dimensions=dimensions,
            start_date=start_date,
            end_date=end_date,
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    data: dict[str, Any] = {"columns": out["columns"], "rows": out["rows"]}
    return success_with_quota(data, outcome)
