"""get_portfolio_report tool (spec 2026-07-10, ADR §3.10).

The flagship weekly view: one row per channel with period totals and
period-over-period deltas (views, revenue), plus YPP progress for
non-monetized channels. channels omitted = all channels the calling token may
see. NO time series — drill down with get_channel_report. Charges 3 units per
channel against each channel's own #analytics bucket.

Revenue semantics: per-channel and portfolio-total figures are ESTIMATED AD +
PREMIUM revenue only (memberships/Super Chat/Shopping are not exposed by the
API), lag ~2 days (see period.revenue_complete_until; null when the requested
window lies entirely within the lag) and are adjusted at month end.

Possible error codes:
  validation_error, upstream_error (only when EVERY channel fails)
Per-channel failures — including api_not_enabled (YouTube Data or Analytics API
disabled in the GCP project) — appear in data.failures without failing the call.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_portfolio_report")
    async def get_portfolio_report(
        channels: list[str] | None = None,
        period: Literal["7d", "28d", "90d", "365d", "lifetime"] = "28d",
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> ToolResult:
        """Portfolio-wide weekly view: one row per channel with totals and
        vs-prior-period deltas; YPP progress for non-monetized channels.
        Read-only. Charges 3 Analytics units per channel, against each channel's
        own #analytics bucket."""
        return await run_tool(
            ctx,
            tool="get_portfolio_report",
            channel=None,
            delegate=lambda deps: deps.portfolio_report.run_get_portfolio_report(
                deps=deps,
                channels=channels,
                period=period,
                start_date=start_date.isoformat() if start_date else None,
                end_date=end_date.isoformat() if end_date else None,
                actor=deps.actor,
            ),
        )
