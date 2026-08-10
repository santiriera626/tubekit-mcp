"""request_ingest_upload must be registered as an MCP tool (the service exists
but was unreachable until added to _REGISTRARS)."""

from __future__ import annotations

import pytest

from tubekit.config import Settings
from tubekit.server import build_app


@pytest.mark.asyncio
async def test_request_ingest_upload_tool_is_registered(
    channels_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TUBEKIT_INGEST_UPLOAD_URL_BASE", raising=False)
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    tools = await built.mcp.list_tools()
    assert "request_ingest_upload" in {t.name for t in tools}
