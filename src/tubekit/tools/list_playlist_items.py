"""list_playlist_items tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="list_playlist_items")
    async def list_playlist_items(
        channel: str,
        playlist_id: str,
        page_size: int = 50,
        page_token: str | None = None,
    ) -> ToolResult:
        """List one playlist's videos in order.

        Returns each entry's ``playlist_item_id`` — the handle that
        ``remove_from_playlist`` and ``reorder_playlist_item`` require, since
        both key off the item, not the video. Charges 1 Data-v3 unit."""
        return await run_tool(
            ctx,
            tool="list_playlist_items",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_list_playlist_items(
                deps=deps,
                channel=channel,
                playlist_id=playlist_id,
                page_size=page_size,
                page_token=page_token,
                actor=deps.actor,
            ),
        )
