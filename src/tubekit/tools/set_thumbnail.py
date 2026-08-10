"""set_thumbnail tool (ADR §3.3).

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
    @mcp.tool(name="set_thumbnail")
    async def set_thumbnail(channel: str, video_id: str, thumbnail_path: str) -> ToolResult:
        """Set a thumbnail on an existing video. Inherently idempotent (PUT-like);
        no idempotency ledger row. Charges 50 Data-v3 units."""
        return await run_tool(
            ctx,
            tool="set_thumbnail",
            channel=channel,
            delegate=lambda deps: deps.thumbnail.run_set_thumbnail(
                deps=deps,
                channel=channel,
                video_id=video_id,
                thumbnail_path=thumbnail_path,
                actor=deps.actor,
            ),
        )
