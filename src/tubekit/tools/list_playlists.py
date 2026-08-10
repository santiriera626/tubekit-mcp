"""list_playlists tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="list_playlists")
    async def list_playlists(
        channel: str, page_size: int = 50, page_token: str | None = None
    ) -> ToolResult:
        """List the channel's own playlists (id, title, privacy, item count).

        Read-only. Charges 1 Data-v3 unit."""
        return await run_tool(
            ctx,
            tool="list_playlists",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_list_playlists(
                deps=deps,
                channel=channel,
                page_size=page_size,
                page_token=page_token,
                actor=deps.actor,
            ),
        )
