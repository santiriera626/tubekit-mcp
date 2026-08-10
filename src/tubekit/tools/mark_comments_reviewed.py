"""mark_comments_reviewed tool (spec 2026-07-14 §4.4). Local-only write: it
never mutates YouTube, so it needs no approval guardrail.

Possible error codes:
  validation_error
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.services.deps import ServiceDeps
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="mark_comments_reviewed")
    async def mark_comments_reviewed(
        channel: str,
        ids: list[str] | None = None,
        video_id: str | None = None,
        all_unread: bool = False,
        state: str = "read",
    ) -> ToolResult:
        """Close the triage: set local state (read|flagged_for_reply|unread) on
        explicit ids OR all_unread=true (optionally per video). 0 quota units.
        Listing never auto-marks — this call is the only way to mark."""

        def _delegate(deps: ServiceDeps) -> ToolResult:
            result: ToolResult = deps.comments.run_mark_comments_reviewed(
                deps=deps,
                channel=channel,
                ids=ids,
                video_id=video_id,
                all_unread=all_unread,
                state=state,
                actor=deps.actor,
            )
            return result

        return await run_tool(
            ctx, tool="mark_comments_reviewed", channel=channel, delegate=_delegate
        )
