"""The four comments tools register and dispatch to ctx.deps.comments.run_*
with correctly-passed args (spec 2026-07-14 §4)."""

from __future__ import annotations

from typing import Any

import pytest

from tubekit.config import Settings
from tubekit.models.envelope import ToolResultSuccess
from tubekit.server import build_app


class _FakeCommentsService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _record(self, name: str, kwargs: dict[str, Any]) -> ToolResultSuccess:
        self.calls.append((name, kwargs))
        return ToolResultSuccess(data={"ok": name})

    def run_get_comments_digest(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("digest", kwargs)

    def run_list_comments(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("list", kwargs)

    def run_get_comment_thread(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("thread", kwargs)

    def run_mark_comments_reviewed(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("mark", kwargs)


@pytest.mark.asyncio
async def test_all_four_tools_registered(channels_path: str) -> None:
    built = build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=channels_path
    )
    tools = {t.name for t in await built.mcp.list_tools()}
    assert {
        "get_comments_digest",
        "list_comments",
        "get_comment_thread",
        "mark_comments_reviewed",
    } <= tools


@pytest.mark.asyncio
async def test_tools_dispatch_with_defaults(channels_path: str) -> None:
    built = build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=channels_path
    )
    fake = _FakeCommentsService()
    built.ctx.deps.comments = fake  # type: ignore[assignment]

    await built.mcp.call_tool("get_comments_digest", {})
    await built.mcp.call_tool("list_comments", {"channel": "alpha"})
    await built.mcp.call_tool(
        "get_comment_thread", {"channel": "alpha", "comment_id": "c1"}
    )
    await built.mcp.call_tool(
        "mark_comments_reviewed", {"channel": "alpha", "all_unread": True}
    )

    names = [name for name, _ in fake.calls]
    assert names == ["digest", "list", "thread", "mark"]

    digest = fake.calls[0][1]
    assert digest["channels"] is None
    assert digest["force_sync"] is False
    assert digest["deps"] is built.ctx.deps

    listing = fake.calls[1][1]
    assert listing["only"] == "unread"
    assert listing["page_size"] == 20
    assert listing["page"] == 1

    mark = fake.calls[3][1]
    assert mark["ids"] is None
    assert mark["all_unread"] is True
    assert mark["state"] == "read"
