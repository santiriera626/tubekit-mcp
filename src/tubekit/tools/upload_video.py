"""upload_video tool (ADR §3.2, D5, D6).

Possible error codes:
  validation_error, compliance_violation, quota_exceeded,
  oauth_channel_expired, idempotency_conflict, upstream_error,
  api_not_enabled (YouTube Data API disabled in the GCP project)
"""

from __future__ import annotations

from typing import Literal

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.models.video import VideoMetadata
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="upload_video")
    async def upload_video(
        channel: str,
        video_path: str,
        metadata: VideoMetadata,
        idempotency_key: str,
        privacy_status: Literal["private", "unlisted", "public"] = "private",
        notify_subscribers: bool = False,
    ) -> ToolResult:
        """Upload a video after a compliance gate.

        Runs validate_compliance internally and aborts with compliance_violation
        if `passed=false`. Idempotent via `idempotency_key` (D6): a replay with
        the same video_sha256 returns the cached result (`replay=true`) without
        re-calling YouTube; a different hash for the same key returns
        idempotency_conflict. Charges 1600 Data-v3 units (D5).
        """
        return await run_tool(
            ctx,
            tool="upload_video",
            channel=channel,
            delegate=lambda deps: deps.upload.run_upload(
                deps=deps,
                channel=channel,
                video_path=video_path,
                metadata=metadata,
                idempotency_key=idempotency_key,
                privacy_status=privacy_status,
                notify_subscribers=notify_subscribers,
                actor=deps.actor,
            ),
        )
