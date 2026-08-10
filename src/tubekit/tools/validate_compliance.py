"""validate_compliance tool (ADR §3.1, D4).

Possible error codes:
  validation_error            (in-tool: bad input the schema didn't catch)
  auth_insufficient_scope     (HTTP transport only; raised by middleware, JSON-RPC)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.models.video import VideoMetadata
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="validate_compliance")
    async def validate_compliance(
        channel: str,
        metadata: VideoMetadata,
        thumbnail_present: bool = False,
    ) -> ToolResult:
        """Run the rule registry against VideoMetadata; return a ComplianceReport.

        Pure-local: no YouTube call, zero quota cost. The returned data is the
        dumped ComplianceReport. Even when compliance fails this tool returns
        ok=True with the report in `data` (the report itself carries
        `passed=false`); the COMPLIANCE_VIOLATION failure envelope is reserved
        for tools that *gate* on compliance (upload_video, update_metadata).
        """
        return await run_tool(
            ctx,
            tool="validate_compliance",
            channel=channel,
            delegate=lambda deps: deps.compliance.run_validation(
                deps=deps,
                channel=channel,
                metadata=metadata,
                thumbnail_present=thumbnail_present,
                actor=deps.actor,
            ),
        )
