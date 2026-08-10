"""get_comment_thread tool (spec 2026-07-14 §4.3).

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error, not_found,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.services.deps import ServiceDeps
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_comment_thread")
    async def get_comment_thread(channel: str, comment_id: str) -> ToolResult:
        """One thread in full: untruncated text + all replies (live fetch).
        Charges 2 Data-v3 units."""

        def _delegate(deps: ServiceDeps) -> ToolResult:
            result: ToolResult = deps.comments.run_get_comment_thread(
                deps=deps, channel=channel, comment_id=comment_id, actor=deps.actor
            )
            return result

        return await run_tool(ctx, tool="get_comment_thread", channel=channel, delegate=_delegate)
