"""get_channel_report tool (spec 2026-07-10, ADR §3.10).

Read-only single-channel health report: period totals + trend series, top
videos, traffic sources, Shorts/long-form split, monetization-or-YPP block,
lifetime snapshot. Charges 7 units against the SEPARATE #analytics bucket.

Revenue semantics: figures are ESTIMATED AD + PREMIUM revenue only
(memberships/Super Chat/Shopping are not exposed by the API), lag ~2 days
(see period.revenue_complete_until; null when the requested window lies
entirely within the lag) and are adjusted at month end. When the
channel is monetized (monetization.status == "ok") top_videos also carries a
per-video estimated_revenue column plus a revenue-sorted top_videos.by_revenue
list, and content_type carries a per-type estimated_revenue column; all priced
in monetization.currency (USD). A null estimated_revenue in a top_videos row
means the video is outside the top-10-by-revenue set, not zero revenue. Thumbnail impressions/CTR are not available in
the targeted API — the BROWSE+SUGGESTED traffic-source share is the documented
proxy. For ad-hoc queries beyond this report, use get_analytics.

Possible error codes:
  validation_error, quota_exceeded (Analytics bucket),
  oauth_channel_expired, upstream_error,
  api_not_enabled (YouTube Data or Analytics API disabled in the GCP project)
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_channel_report")
    async def get_channel_report(
        channel: str,
        period: Literal["7d", "28d", "90d", "365d", "lifetime"] = "28d",
        start_date: date | None = None,
        end_date: date | None = None,
        granularity: Literal["auto", "day", "week", "month"] = "auto",
    ) -> ToolResult:
        """Single-channel health report: growth, engagement, top videos,
        traffic mix, Shorts/long-form split, and revenue (estimated ad+Premium)
        or YPP progress when not monetized. Read-only. Charges 7 Analytics units."""
        return await run_tool(
            ctx,
            tool="get_channel_report",
            channel=channel,
            delegate=lambda deps: deps.channel_report.run_get_channel_report(
                deps=deps,
                channel=channel,
                period=period,
                start_date=start_date.isoformat() if start_date else None,
                end_date=end_date.isoformat() if end_date else None,
                granularity=granularity,
                actor=deps.actor,
            ),
        )
