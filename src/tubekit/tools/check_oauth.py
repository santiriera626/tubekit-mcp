"""check_oauth tool — zero-quota OAuth liveness pre-flight (ADR D9).

Read-only probe: refreshes a channel's stored grant against Google's OAuth token
endpoint (no Data API call → ZERO quota) and reports whether it still works plus
the access-token expiry. Run it before a quota-spending tool to avoid burning
units on a channel whose grant has been revoked. Like ``tubekit.health`` it
makes no upstream YouTube call, so it should sit in every API token's
``allowed_tools``.

Possible error codes: validation_error (unknown channel).
"""

from __future__ import annotations

from fastmcp import FastMCP

from tubekit.models.envelope import ToolResult
from tubekit.tools._context import AppContext, run_tool


def register(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="check_oauth")
    async def check_oauth(channel: str) -> ToolResult:
        """Validate a channel's OAuth grant without spending YouTube quota.

        Refreshes the stored refresh token (OAuth token endpoint only) and returns
        ``oauth_ok``, ``valid_until_unix`` (the access-token expiry) and the
        resolved ``channel_id`` (so the caller can assert the alias is bound to the
        expected brand at zero quota). A revoked or expired grant returns
        ``oauth_ok=False`` rather than an error. Charges 0 quota — safe to call as
        a pre-flight before any Data-v3 tool."""
        return await run_tool(
            ctx,
            tool="check_oauth",
            channel=channel,
            delegate=lambda deps: deps.preflight.run_check_oauth(
                deps=deps, channel=channel, actor=deps.actor
            ),
        )
