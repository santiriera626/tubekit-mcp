"""get_video_report tool (spec 2026-07-10, ADR §3.10).

Read-only per-video deep dive: metadata + lifetime stats, period performance
(views, retention proxy average_view_percentage, watch time, engagement),
traffic sources, and per-video revenue (estimated ad + Premium only) when the
channel is monetized. period="lifetime" (default) starts at the video's
publication date. Charges 5 units against the SEPARATE #analytics bucket.
The full retention curve is not included — use get_analytics with
dimensions=elapsedVideoTimeRatio and filters=video==<id>.

Revenue semantics: per-video figures are ESTIMATED AD + PREMIUM revenue only
(memberships/Super Chat/Shopping are not exposed by the API), lag ~2 days
(see monetization.revenue.revenue_complete_until; null when the requested
window lies entirely within the lag) and are adjusted at month end.

Possible error codes:
  validation_error, quota_exceeded (Analytics bucket),
  oauth_channel_expired, not_found, upstream_error,
  api_not_enabled (YouTube Data or Analytics API disabled in the GCP project)
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_video_report")
    async def get_video_report(
        channel: str,
        video_id: str,
        period: Literal["7d", "28d", "90d", "365d", "lifetime"] = "lifetime",
        start_date: date | None = None,
        end_date: date | None = None,
        granularity: Literal["auto", "day", "week", "month"] = "auto",
    ) -> ToolResult:
        """Per-video performance deep dive with retention proxy and revenue
        (estimated ad+Premium) when monetized; lifetime window by default.
        Read-only. Charges 5 Analytics units."""
        return await run_tool(
            ctx,
            tool="get_video_report",
            channel=channel,
            delegate=lambda deps: deps.video_report.run_get_video_report(
                deps=deps,
                channel=channel,
                video_id=video_id,
                period=period,
                start_date=start_date.isoformat() if start_date else None,
                end_date=end_date.isoformat() if end_date else None,
                granularity=granularity,
                actor=deps.actor,
            ),
        )
