"""reorder_playlist_item tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="reorder_playlist_item")
    async def reorder_playlist_item(
        channel: str,
        playlist_id: str,
        playlist_item_id: str,
        video_id: str,
        position: int,
    ) -> ToolResult:
        """Move an entry to ``position`` within its playlist (0 = first).

        All four ids are required: ``playlistItems.update`` replaces the whole
        snippet, so ``playlist_id`` and ``video_id`` have to be resent even
        though they do not change. All of them come from one
        ``list_playlist_items`` call. Charges 50 Data-v3 units."""
        return await run_tool(
            ctx,
            tool="reorder_playlist_item",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_reorder_playlist_item(
                deps=deps,
                channel=channel,
                playlist_id=playlist_id,
                playlist_item_id=playlist_item_id,
                video_id=video_id,
                position=position,
                actor=deps.actor,
            ),
        )
