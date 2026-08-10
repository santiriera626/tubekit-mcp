"""request_ingest_upload tool: issue a one-time brokered upload URL.

Possible error codes: validation_error, precondition_failed.
The blob itself travels over the separate PUT /ingest/<token> endpoint, never
over MCP/JSON-RPC.
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="request_ingest_upload")
    async def request_ingest_upload(
        channel: str,
        filename: str,
        size_bytes: int,
        sha256: str,
    ) -> ToolResult:
        """Issue a one-time URL to PUT a video file the server then ingests.

        Returns the upload_url, a ready-to-run curl command, and the internal
        video_path to pass to upload_video once the transfer completes. MCP
        cannot carry multi-GB blobs, so the bytes travel over the returned PUT
        URL (same Bearer token), verified by size + sha256 before publish.
        """
        return await run_tool(
            ctx,
            tool="request_ingest_upload",
            channel=channel,
            delegate=lambda deps: deps.ingest.run_request_ingest_upload(
                deps=deps,
                channel=channel,
                filename=filename,
                size_bytes=size_bytes,
                sha256=sha256,
                actor=deps.actor,
            ),
        )
