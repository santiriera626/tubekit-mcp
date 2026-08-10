"""remove_from_playlist tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="remove_from_playlist")
    async def remove_from_playlist(channel: str, playlist_item_id: str) -> ToolResult:
        """Remove one entry from a playlist. Charges 50 Data-v3 units.

        Takes the ``playlist_item_id`` from ``list_playlist_items``, NOT a video
        id: the same video can sit in a list twice, so the video alone does not
        identify what to remove. The video itself is untouched."""
        return await run_tool(
            ctx,
            tool="remove_from_playlist",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_remove_from_playlist(
                deps=deps,
                channel=channel,
                playlist_item_id=playlist_item_id,
                actor=deps.actor,
            ),
        )
