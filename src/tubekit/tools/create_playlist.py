"""create_playlist tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="create_playlist")
    async def create_playlist(
        channel: str,
        title: str,
        description: str = "",
        privacy_status: str = "private",
    ) -> ToolResult:
        """Create a playlist on the channel. Charges 50 Data-v3 units.

        Defaults to **private**: a public playlist is an outward-facing change to
        a live channel, so going public is an explicit act, never a default.
        Not idempotent — calling twice creates two lists."""
        return await run_tool(
            ctx,
            tool="create_playlist",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_create_playlist(
                deps=deps,
                channel=channel,
                title=title,
                description=description,
                privacy_status=privacy_status,
                actor=deps.actor,
            ),
        )
