"""list_comments tool (spec 2026-07-14 §4.2).

Possible error codes:
  validation_error, quota_exceeded, oauth_channel_expired, upstream_error,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.services.deps import ServiceDeps
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="list_comments")
    async def list_comments(
        channel: str,
        video_id: str | None = None,
        only: str = "unread",
        search: str | None = None,
        order: str = "time",
        page_size: int = 20,
        page: int = 1,
    ) -> ToolResult:
        """Compact comment listing from the local mirror (only:
        unread|unanswered|held|spam|flagged|all). Charges 1 Data-v3 unit."""

        def _delegate(deps: ServiceDeps) -> ToolResult:
            result: ToolResult = deps.comments.run_list_comments(
                deps=deps,
                channel=channel,
                video_id=video_id,
                only=only,
                search=search,
                order=order,
                page_size=page_size,
                page=page,
                actor=deps.actor,
            )
            return result

        return await run_tool(ctx, tool="list_comments", channel=channel, delegate=_delegate)
