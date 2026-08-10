"""``serverInfo.version`` in the MCP handshake must be the tubekit-mcp
release, not whatever version the FastMCP library pin happens to resolve to —
MCP clients surface and log it for support and debugging."""

from __future__ import annotations

from pathlib import Path

import pytest

from tubekit import __version__
from tubekit.config import Settings
from tubekit.server import build_app


def test_mcp_handshake_reports_package_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    channels = tmp_path / "channels.toml"
    channels.write_text("", encoding="utf-8")
    built = build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=str(channels)
    )
    assert built.mcp.version == __version__
