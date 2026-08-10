"""check_oauth must be registered as an MCP tool — the zero-quota OAuth pre-flight
the consuming team needs to validate a grant before spending Data-v3 units."""

from __future__ import annotations

import pytest

from tubekit.config import Settings
from tubekit.server import build_app


@pytest.mark.asyncio
async def test_check_oauth_tool_is_registered(channels_path: str) -> None:
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    tools = await built.mcp.list_tools()
    assert "check_oauth" in {t.name for t in tools}
