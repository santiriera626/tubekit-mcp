"""get_video_report must be registered as an MCP tool and dispatch to
ctx.deps.video_report.run_get_video_report with correctly-serialised args
(spec 2026-07-10, ADR §3.10, Task 8)."""

from __future__ import annotations

from typing import Any

import pytest

from tubekit.config import Settings
from tubekit.models.envelope import ToolResultSuccess
from tubekit.server import build_app


class _FakeVideoReportService:
    """Records every call so tests can assert on the kwargs the tool passed."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_get_video_report(self, **kwargs: Any) -> ToolResultSuccess:
        self.calls.append(kwargs)
        return ToolResultSuccess(data={"channel": kwargs["channel"]})


@pytest.mark.asyncio
async def test_get_video_report_tool_is_registered(channels_path: str) -> None:
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    tools = await built.mcp.list_tools()
    assert "get_video_report" in {t.name for t in tools}


@pytest.mark.asyncio
async def test_get_video_report_dispatches_with_defaults(channels_path: str) -> None:
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    fake = _FakeVideoReportService()
    built.ctx.deps.video_report = fake  # type: ignore[assignment]

    await built.mcp.call_tool(
        "get_video_report", {"channel": "alpha", "video_id": "vid123"}
    )

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["channel"] == "alpha"
    assert call["video_id"] == "vid123"
    assert call["period"] == "lifetime"
    assert call["start_date"] is None
    assert call["end_date"] is None
    assert call["granularity"] == "auto"
    assert call["actor"] == built.ctx.deps.actor
    assert call["deps"] is built.ctx.deps


@pytest.mark.asyncio
async def test_get_video_report_serialises_dates_to_iso_strings(channels_path: str) -> None:
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    fake = _FakeVideoReportService()
    built.ctx.deps.video_report = fake  # type: ignore[assignment]

    await built.mcp.call_tool(
        "get_video_report",
        {
            "channel": "alpha",
            "video_id": "vid123",
            "period": "90d",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
            "granularity": "week",
        },
    )

    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["video_id"] == "vid123"
    assert call["period"] == "90d"
    assert call["granularity"] == "week"
    assert call["start_date"] == "2026-01-01"
    assert isinstance(call["start_date"], str)
    assert call["end_date"] == "2026-01-31"
    assert isinstance(call["end_date"], str)
