"""get_analytics tool (ADR §3.6).

Possible error codes:
  validation_error, quota_exceeded (Analytics bucket),
  oauth_channel_expired, upstream_error,
  api_not_enabled (YouTube Analytics API disabled in the GCP project)
"""

from __future__ import annotations

from datetime import date

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_analytics")
    async def get_analytics(
        channel: str,
        metrics: list[str],
        start_date: date,
        end_date: date,
        dimensions: list[str] | None = None,
    ) -> ToolResult:
        """Pull channel-level analytics over a window. Charges 1 unit against the
        SEPARATE #analytics bucket (not Data v3). The service takes ISO date
        strings (Plan 00 Seam 9), so the `date` inputs are serialised here."""
        return await run_tool(
            ctx,
            tool="get_analytics",
            channel=channel,
            delegate=lambda deps: deps.analytics_service.run_get_analytics(
                deps=deps,
                channel=channel,
                metrics=metrics,
                dimensions=dimensions or ["day"],
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                actor=deps.actor,
            ),
        )
