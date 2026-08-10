"""YouTubeClient playlist surface (playlists.* + playlistItems.*).

The fakes mirror tests/unit/upstream/test_youtube_client.py: a `_FakeExecutable`
that records `.execute()` calls, resource objects that capture their kwargs, and
a service exposing them. What is asserted here is the *request shape* — which
`part` goes up, which body fields travel — because that is exactly what a 400
from Google punishes and what a mock cannot discover on its own.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from tubekit.upstream.errors import UpstreamError
from tubekit.upstream.youtube_client import YouTubeClient


class _FakeExecutable:
    def __init__(self, *, result: object = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls = 0

    def execute(self) -> object:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


class _FakeResource:
    """Captures the kwargs of list/insert/update/delete and returns the executable."""

    def __init__(self, executable: object) -> None:
        self._executable = executable
        self.list_kwargs: dict[str, Any] | None = None
        self.insert_kwargs: dict[str, Any] | None = None
        self.update_kwargs: dict[str, Any] | None = None
        self.delete_kwargs: dict[str, Any] | None = None

    def list(self, **kwargs: Any) -> object:
        self.list_kwargs = kwargs
        return self._executable

    def insert(self, **kwargs: Any) -> object:
        self.insert_kwargs = kwargs
        return self._executable

    def update(self, **kwargs: Any) -> object:
        self.update_kwargs = kwargs
        return self._executable

    def delete(self, **kwargs: Any) -> object:
        self.delete_kwargs = kwargs
        return self._executable


class _FakeService:
    def __init__(
        self, *, playlists: object = None, playlist_items: object = None
    ) -> None:
        self._playlists = playlists
        self._playlist_items = playlist_items

    def playlists(self) -> object:
        return self._playlists

    def playlistItems(self) -> object:  # googleapiclient's own casing
        return self._playlist_items


def _client(service: object) -> YouTubeClient:
    return YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: service
    )


def _http_error(status: int) -> Exception:
    from googleapiclient.errors import HttpError

    class _Resp:
        def __init__(self, s: int) -> None:
            self.status = s
            self.reason = "err"

    return cast(
        Exception, HttpError(resp=_Resp(status), content=b'{"error":{"message":"x"}}')
    )


# --------------------------------------------------------------------------- #
# playlists.list / playlists.insert
# --------------------------------------------------------------------------- #


def test_list_playlists_asks_for_mine_and_returns_raw_page() -> None:
    page = {"items": [{"id": "PL1"}], "nextPageToken": "N"}
    res = _FakeResource(_FakeExecutable(result=page))
    got = _client(_FakeService(playlists=res)).list_playlists(page_size=25)

    assert got == page
    assert res.list_kwargs is not None
    # `mine=True` is what scopes the query to the authenticated channel; without
    # it playlists.list needs an explicit id/channelId and returns nothing useful.
    assert res.list_kwargs["mine"] is True
    assert res.list_kwargs["maxResults"] == 25
    assert "snippet" in res.list_kwargs["part"]
    assert "status" in res.list_kwargs["part"]


def test_create_playlist_sends_snippet_and_status_and_returns_id() -> None:
    res = _FakeResource(
        _FakeExecutable(result={"id": "PLnew", "snippet": {"title": "T"}})
    )
    got = _client(_FakeService(playlists=res)).create_playlist(
        title="Sample Title B", description="d", privacy_status="private"
    )

    assert got["id"] == "PLnew"
    assert res.insert_kwargs is not None
    assert res.insert_kwargs["part"] == "snippet,status"
    body = res.insert_kwargs["body"]
    assert body["snippet"]["title"] == "Sample Title B"
    assert body["snippet"]["description"] == "d"
    assert body["status"]["privacyStatus"] == "private"


# --------------------------------------------------------------------------- #
# playlistItems.list / insert / update / delete
# --------------------------------------------------------------------------- #


def test_list_playlist_items_scopes_to_the_playlist() -> None:
    page: dict[str, Any] = {"items": [], "nextPageToken": None}
    res = _FakeResource(_FakeExecutable(result=page))
    _client(_FakeService(playlist_items=res)).list_playlist_items(
        playlist_id="PL1", page_size=10
    )

    assert res.list_kwargs is not None
    assert res.list_kwargs["playlistId"] == "PL1"
    assert res.list_kwargs["maxResults"] == 10


def test_add_playlist_item_builds_the_resource_id_block() -> None:
    res = _FakeResource(_FakeExecutable(result={"id": "PLI1"}))
    _client(_FakeService(playlist_items=res)).add_playlist_item(
        playlist_id="PL1", video_id="vid1"
    )

    assert res.insert_kwargs is not None
    assert res.insert_kwargs["part"] == "snippet"
    snippet = res.insert_kwargs["body"]["snippet"]
    assert snippet["playlistId"] == "PL1"
    assert snippet["resourceId"] == {"kind": "youtube#video", "videoId": "vid1"}
    # No position given -> the key must be ABSENT, not None: YouTube rejects a
    # null position, and omitting it means "append at the end".
    assert "position" not in snippet


def test_add_playlist_item_forwards_an_explicit_position() -> None:
    res = _FakeResource(_FakeExecutable(result={"id": "PLI1"}))
    _client(_FakeService(playlist_items=res)).add_playlist_item(
        playlist_id="PL1", video_id="vid1", position=0
    )

    assert res.insert_kwargs is not None
    assert res.insert_kwargs["body"]["snippet"]["position"] == 0


def test_move_playlist_item_resends_playlist_and_resource_id() -> None:
    """The gotcha that costs a 400: playlistItems.update REPLACES the snippet.

    Sending only `id` + `position` drops playlistId/resourceId from the resource
    and Google answers 400. The whole snippet has to travel on every move.
    """
    res = _FakeResource(_FakeExecutable(result={"id": "PLI1"}))
    _client(_FakeService(playlist_items=res)).move_playlist_item(
        playlist_item_id="PLI1", playlist_id="PL1", video_id="vid1", position=3
    )

    assert res.update_kwargs is not None
    assert res.update_kwargs["part"] == "snippet"
    body = res.update_kwargs["body"]
    assert body["id"] == "PLI1"
    assert body["snippet"]["playlistId"] == "PL1"
    assert body["snippet"]["resourceId"] == {"kind": "youtube#video", "videoId": "vid1"}
    assert body["snippet"]["position"] == 3


def test_remove_playlist_item_deletes_by_item_id() -> None:
    res = _FakeResource(_FakeExecutable(result=""))
    _client(_FakeService(playlist_items=res)).remove_playlist_item(
        playlist_item_id="PLI1"
    )

    assert res.delete_kwargs is not None
    assert res.delete_kwargs["id"] == "PLI1"


# --------------------------------------------------------------------------- #
# Error mapping — the shared _call wrapper must cover the new operations too
# --------------------------------------------------------------------------- #


def test_playlist_errors_travel_as_upstream_error() -> None:
    res = _FakeResource(_FakeExecutable(error=_http_error(404)))
    client = _client(_FakeService(playlist_items=res))
    with pytest.raises(UpstreamError):
        client.remove_playlist_item(playlist_item_id="nope")


def test_playlist_call_retries_a_retryable_status_exactly_once() -> None:
    calls = {"n": 0}

    class _Flaky:
        def execute(self) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise _http_error(503)
            return {"id": "PLnew"}

    res = _FakeResource(_Flaky())
    got = _client(_FakeService(playlists=res)).create_playlist(
        title="T", description="", privacy_status="private"
    )
    assert got["id"] == "PLnew"
    assert calls["n"] == 2
