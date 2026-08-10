"""get_video_status tool (ADR §3.5).

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired,
  upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_video_status")
    async def get_video_status(channel: str, video_id: str) -> ToolResult:
        """Read upload/processing/privacy status of a video. Read-only (span only,
        no audit row). Charges 1 Data-v3 unit."""
        return await run_tool(
            ctx,
            tool="get_video_status",
            channel=channel,
            delegate=lambda deps: deps.status.run_get_video_status(
                deps=deps, channel=channel, video_id=video_id, actor=deps.actor
            ),
        )
