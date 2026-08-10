"""The six playlist tools register and dispatch to ctx.deps.playlists.run_*."""

from __future__ import annotations

from typing import Any

import pytest

from tubekit.config import Settings
from tubekit.models.envelope import ToolResultSuccess
from tubekit.server import build_app

TOOL_NAMES = {
    "list_playlists",
    "list_playlist_items",
    "create_playlist",
    "update_playlist",
    "add_to_playlist",
    "remove_from_playlist",
    "reorder_playlist_item",
}


class _FakePlaylistsService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _record(self, name: str, kwargs: dict[str, Any]) -> ToolResultSuccess:
        self.calls.append((name, kwargs))
        return ToolResultSuccess(data={"ok": name})

    def run_list_playlists(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("list_playlists", kwargs)

    def run_list_playlist_items(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("list_playlist_items", kwargs)

    def run_create_playlist(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("create_playlist", kwargs)

    def run_update_playlist(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("update_playlist", kwargs)

    def run_add_to_playlist(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("add_to_playlist", kwargs)

    def run_remove_from_playlist(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("remove_from_playlist", kwargs)

    def run_reorder_playlist_item(self, **kwargs: Any) -> ToolResultSuccess:
        return self._record("reorder_playlist_item", kwargs)


def _build(channels_path: str) -> Any:
    return build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=channels_path
    )


@pytest.mark.asyncio
async def test_all_six_tools_registered(channels_path: str) -> None:
    built = _build(channels_path)
    tools = {t.name for t in await built.mcp.list_tools()}
    assert tools >= TOOL_NAMES


@pytest.mark.asyncio
async def test_tools_dispatch_with_their_arguments(channels_path: str) -> None:
    built = _build(channels_path)
    fake = _FakePlaylistsService()
    built.ctx.deps.playlists = fake  # type: ignore[assignment]

    await built.mcp.call_tool("list_playlists", {"channel": "alpha"})
    await built.mcp.call_tool(
        "list_playlist_items", {"channel": "alpha", "playlist_id": "PL1"}
    )
    await built.mcp.call_tool(
        "create_playlist", {"channel": "alpha", "title": "Sample Title"}
    )
    await built.mcp.call_tool(
        "update_playlist", {"channel": "alpha", "playlist_id": "PL1", "title": "Other"}
    )
    await built.mcp.call_tool(
        "add_to_playlist",
        {"channel": "alpha", "playlist_id": "PL1", "video_id": "vid1"},
    )
    await built.mcp.call_tool(
        "remove_from_playlist", {"channel": "alpha", "playlist_item_id": "PLI1"}
    )
    await built.mcp.call_tool(
        "reorder_playlist_item",
        {
            "channel": "alpha",
            "playlist_id": "PL1",
            "playlist_item_id": "PLI1",
            "video_id": "vid1",
            "position": 0,
        },
    )

    assert [name for name, _ in fake.calls] == [
        "list_playlists",
        "list_playlist_items",
        "create_playlist",
        "update_playlist",
        "add_to_playlist",
        "remove_from_playlist",
        "reorder_playlist_item",
    ]
    by_name = dict(fake.calls)
    assert by_name["create_playlist"]["title"] == "Sample Title"
    assert by_name["add_to_playlist"]["video_id"] == "vid1"
    assert by_name["reorder_playlist_item"]["position"] == 0


@pytest.mark.asyncio
async def test_create_playlist_privacy_defaults_to_private_at_the_tool_boundary(
    channels_path: str,
) -> None:
    """The safe default has to live in the tool signature too: an MCP client that
    omits privacy_status must not get a public list by accident."""
    built = _build(channels_path)
    fake = _FakePlaylistsService()
    built.ctx.deps.playlists = fake  # type: ignore[assignment]

    await built.mcp.call_tool("create_playlist", {"channel": "alpha", "title": "T"})

    assert dict(fake.calls)["create_playlist"]["privacy_status"] == "private"
