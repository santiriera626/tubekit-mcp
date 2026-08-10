"""get_comments_digest tool (spec 2026-07-14 §4.1).

Possible error codes:
  validation_error, upstream_error (only when EVERY channel fails)
Per-channel failures — including api_not_enabled (YouTube Data API disabled in
the GCP project) — appear in data.failures without failing the call.
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.services.deps import ServiceDeps
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="get_comments_digest")
    async def get_comments_digest(
        channels: list[str] | None = None, force_sync: bool = False
    ) -> ToolResult:
        """Portfolio-wide comment counts (unread/unanswered/held/spam, per
        video). channels omitted = all. Charges 4 Data-v3 units per channel."""

        def _delegate(deps: ServiceDeps) -> ToolResult:
            result: ToolResult = deps.comments.run_get_comments_digest(
                deps=deps, channels=channels, force_sync=force_sync, actor=deps.actor
            )
            return result

        return await run_tool(ctx, tool="get_comments_digest", channel=None, delegate=_delegate)
