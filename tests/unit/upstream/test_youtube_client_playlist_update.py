"""YouTubeClient.get_playlist / update_playlist — request shape."""

from __future__ import annotations

from typing import Any

import pytest

from tubekit.upstream.errors import NotFound
from tubekit.upstream.youtube_client import YouTubeClient


class _FakeExecutable:
    def __init__(self, *, result: object = None) -> None:
        self._result = result
        self.calls = 0

    def execute(self) -> object:
        self.calls += 1
        return self._result


class _FakePlaylists:
    def __init__(self, executable: object) -> None:
        self._executable = executable
        self.list_kwargs: dict[str, Any] | None = None
        self.update_kwargs: dict[str, Any] | None = None

    def list(self, **kwargs: Any) -> object:
        self.list_kwargs = kwargs
        return self._executable

    def update(self, **kwargs: Any) -> object:
        self.update_kwargs = kwargs
        return self._executable


class _FakeService:
    def __init__(self, playlists: object) -> None:
        self._playlists = playlists

    def playlists(self) -> object:
        return self._playlists


def _client(service: object) -> YouTubeClient:
    return YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: service
    )


def test_get_playlist_asks_by_id_and_returns_the_resource() -> None:
    resource = {"id": "PL1", "snippet": {"title": "T"}, "status": {"privacyStatus": "public"}}
    res = _FakePlaylists(_FakeExecutable(result={"items": [resource]}))
    got = _client(_FakeService(res)).get_playlist(playlist_id="PL1")

    assert got == resource
    assert res.list_kwargs is not None
    assert res.list_kwargs["id"] == "PL1"
    # `mine` does NOT go here: it would filter by channel and is incompatible with `id`.
    assert "mine" not in res.list_kwargs
    assert "snippet" in res.list_kwargs["part"]
    assert "status" in res.list_kwargs["part"]


def test_get_playlist_of_a_missing_list_is_not_found() -> None:
    """`playlists.list` with an id that doesn't exist returns HTTP 200 with an
    empty items list, not a 404: without this mapping, the service would read
    `items[0]` and blow up with an IndexError as an internal error instead of
    a clean not_found."""
    res = _FakePlaylists(_FakeExecutable(result={"items": []}))
    with pytest.raises(NotFound):
        _client(_FakeService(res)).get_playlist(playlist_id="nope")


def test_update_playlist_sends_the_id_and_both_full_parts() -> None:
    res = _FakePlaylists(_FakeExecutable(result={"id": "PL1"}))
    _client(_FakeService(res)).update_playlist(
        playlist_id="PL1", title="T", description="D", privacy_status="private"
    )

    assert res.update_kwargs is not None
    assert res.update_kwargs["part"] == "snippet,status"
    body = res.update_kwargs["body"]
    assert body["id"] == "PL1"
    assert body["snippet"] == {"title": "T", "description": "D"}
    assert body["status"] == {"privacyStatus": "private"}
