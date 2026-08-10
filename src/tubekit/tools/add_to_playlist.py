"""add_to_playlist tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="add_to_playlist")
    async def add_to_playlist(
        channel: str, playlist_id: str, video_id: str, position: int | None = None
    ) -> ToolResult:
        """Add a video to a playlist. Charges 50 Data-v3 units.

        ``position`` omitted appends at the end; ``0`` puts it first. YouTube
        allows the same video more than once in a list, so this is NOT
        idempotent — calling twice adds it twice."""
        return await run_tool(
            ctx,
            tool="add_to_playlist",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_add_to_playlist(
                deps=deps,
                channel=channel,
                playlist_id=playlist_id,
                video_id=video_id,
                position=position,
                actor=deps.actor,
            ),
        )
