"""update_metadata tool (ADR §3.4).

Possible error codes:
  validation_error, compliance_violation, quota_exceeded,
  oauth_channel_expired, upstream_error, not_found, precondition_failed,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.models.video import VideoMetadataPatch
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="update_metadata")
    async def update_metadata(
        channel: str, video_id: str, patch: VideoMetadataPatch
    ) -> ToolResult:
        """Partially update a video's metadata. Only the fields you set in ``patch``
        change; the service fetches the current snippet/status and resends the merged
        result, so omitted fields are preserved (a true partial update, not a
        destructive replace). Runs compliance against the post-patch metadata and
        aborts with compliance_violation on failure. Idempotent. Charges 50 Data-v3
        units. Appends a video.metadata_updated audit event with a before/after diff."""
        return await run_tool(
            ctx,
            tool="update_metadata",
            channel=channel,
            delegate=lambda deps: deps.metadata.run_update_metadata(
                deps=deps,
                channel=channel,
                video_id=video_id,
                patch=patch,
                actor=deps.actor,
            ),
        )
