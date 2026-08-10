"""update_playlist tool.

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="update_playlist")
    async def update_playlist(
        channel: str,
        playlist_id: str,
        title: str | None = None,
        description: str | None = None,
        privacy_status: str | None = None,
    ) -> ToolResult:
        """Patch a playlist's title, description or privacy. 50 Data-v3 units.

        Omitted fields are left untouched: the service reads the playlist first
        and merges, because `playlists.update` replaces whole parts and would
        otherwise blank whatever the patch did not mention. Passing an empty
        string is a real value, so deliberate blanking still works.

        Turning a playlist public is an outward-facing change to a live
        channel — confirm intent before calling with privacy_status="public"."""
        return await run_tool(
            ctx,
            tool="update_playlist",
            channel=channel,
            delegate=lambda deps: deps.playlists.run_update_playlist(
                deps=deps,
                channel=channel,
                playlist_id=playlist_id,
                title=title,
                description=description,
                privacy_status=privacy_status,
                actor=deps.actor,
            ),
        )
