"""Playlist services: preconditions, request shaping, audit trail.

The canonical precondition order (audit #3) is re-asserted per WRITE service, not
once for the module: the invariant that a dead grant or a rejected input never
burns quota is what these tests defend, and it only holds where it is checked.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from tubekit.audit.events import EventType
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.services.playlists import (
    run_add_to_playlist,
    run_create_playlist,
    run_list_playlist_items,
    run_list_playlists,
    run_remove_from_playlist,
    run_reorder_playlist_item,
)
from tubekit.upstream.errors import UpstreamError

ACTOR = ("stdio", "local")


class _FakeYT:
    """Records calls; returns canned pages. Any method may be armed to raise."""

    def __init__(self, *, result: Any = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def _record(self, name: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((name, kwargs))
        if self._error is not None:
            raise self._error
        return self._result

    def list_playlists(self, **kw: Any) -> Any:
        return self._record("list_playlists", kw)

    def create_playlist(self, **kw: Any) -> Any:
        return self._record("create_playlist", kw)

    def list_playlist_items(self, **kw: Any) -> Any:
        return self._record("list_playlist_items", kw)

    def add_playlist_item(self, **kw: Any) -> Any:
        return self._record("add_playlist_item", kw)

    def move_playlist_item(self, **kw: Any) -> Any:
        return self._record("move_playlist_item", kw)

    def remove_playlist_item(self, **kw: Any) -> Any:
        return self._record("remove_playlist_item", kw)


def _events(engine: Any) -> list[str]:
    with engine.connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT event_type FROM audit_events"))]


def _quota_rows(engine: Any) -> int:
    with engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar()
    return int(count or 0)


# --------------------------------------------------------------------------- #
# list_playlists (read, 1 unit)
# --------------------------------------------------------------------------- #


def test_list_playlists_maps_items(make_deps) -> None:  # type: ignore[no-untyped-def]
    page = {
        "items": [
            {
                "id": "PL1",
                "snippet": {"title": "Sample Title", "description": "d"},
                "status": {"privacyStatus": "public"},
                "contentDetails": {"itemCount": 3},
            }
        ],
        "nextPageToken": "N",
    }
    deps = make_deps(youtube=_FakeYT(result=page))
    result = run_list_playlists(deps=deps, channel="alpha", actor=ACTOR)

    assert isinstance(result, ToolResultSuccess)
    assert result.data["items"][0] == {
        "playlist_id": "PL1",
        "title": "Sample Title",
        "description": "d",
        "privacy_status": "public",
        "item_count": 3,
    }
    assert result.data["next_page_token"] == "N"


def test_list_playlists_unknown_channel_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"items": []}))
    result = run_list_playlists(deps=deps, channel="ghost", actor=ACTOR)
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_list_playlists_missing_credential_does_not_charge_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"items": []}), store=InMemoryTokenStore())
    result = run_list_playlists(deps=deps, channel="alpha", actor=ACTOR)
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    assert _quota_rows(engine) == 0


# --------------------------------------------------------------------------- #
# list_playlist_items (read, 1 unit)
# --------------------------------------------------------------------------- #


def test_list_playlist_items_exposes_the_item_id_needed_to_remove_or_move(make_deps) -> None:  # type: ignore[no-untyped-def]
    """`playlistItems.delete`/`update` key off the ITEM id, not the video id, so
    the listing has to surface it or removal is unreachable without extra quota."""
    page = {
        "items": [
            {
                "id": "PLI1",
                "snippet": {
                    "title": "Ep 1",
                    "position": 0,
                    "resourceId": {"videoId": "vid1"},
                },
                "status": {"privacyStatus": "public"},
            }
        ],
        "nextPageToken": None,
    }
    deps = make_deps(youtube=_FakeYT(result=page))
    result = run_list_playlist_items(deps=deps, channel="alpha", playlist_id="PL1", actor=ACTOR)

    assert isinstance(result, ToolResultSuccess)
    assert result.data["items"][0] == {
        "playlist_item_id": "PLI1",
        "video_id": "vid1",
        "title": "Ep 1",
        "position": 0,
        "privacy_status": "public",
    }


# --------------------------------------------------------------------------- #
# create_playlist (write, 50 units)
# --------------------------------------------------------------------------- #


def test_create_playlist_returns_id_and_audits(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT(result={"id": "PLnew", "snippet": {"title": "Sample Title"}})
    deps = make_deps(youtube=yt)
    result = run_create_playlist(
        deps=deps,
        channel="alpha",
        title="Sample Title",
        description="d",
        privacy_status="private",
        actor=ACTOR,
    )

    assert isinstance(result, ToolResultSuccess)
    assert result.data["playlist_id"] == "PLnew"
    assert EventType.PLAYLIST_CREATED in _events(engine)


def test_create_playlist_defaults_to_private(make_deps) -> None:  # type: ignore[no-untyped-def]
    """A list is outward-facing the moment it is public. The safe default is the
    one you have to opt OUT of, matching how uploads are staged before release."""
    yt = _FakeYT(result={"id": "PLnew"})
    deps = make_deps(youtube=yt)
    run_create_playlist(deps=deps, channel="alpha", title="T", actor=ACTOR)

    assert yt.calls[0][1]["privacy_status"] == "private"


def test_create_playlist_empty_title_is_validation_error_before_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    """`playlistTitleRequired` is documented: catch it locally rather than pay 50
    units to have Google say the same thing."""
    yt = _FakeYT(result={"id": "PLnew"})
    deps = make_deps(youtube=yt)
    result = run_create_playlist(deps=deps, channel="alpha", title="   ", actor=ACTOR)

    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert yt.calls == []
    assert _quota_rows(engine) == 0


def test_create_playlist_rejects_unknown_privacy_status(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"id": "PLnew"}))
    result = run_create_playlist(
        deps=deps, channel="alpha", title="T", privacy_status="secret", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_create_playlist_upstream_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(
        youtube=_FakeYT(
            error=UpstreamError(
                operation="youtube.playlists.insert", http_status=500, message="boom"
            )
        )
    )
    result = run_create_playlist(deps=deps, channel="alpha", title="T", actor=ACTOR)
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR


# --------------------------------------------------------------------------- #
# add_to_playlist (write, 50 units)
# --------------------------------------------------------------------------- #


def test_add_to_playlist_forwards_ids_and_audits(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT(result={"id": "PLI1", "snippet": {"position": 2}})
    deps = make_deps(youtube=yt)
    result = run_add_to_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", video_id="vid1", actor=ACTOR
    )

    assert isinstance(result, ToolResultSuccess)
    assert result.data["playlist_item_id"] == "PLI1"
    assert result.data["position"] == 2
    assert yt.calls[0][1]["playlist_id"] == "PL1"
    assert yt.calls[0][1]["video_id"] == "vid1"
    assert EventType.PLAYLIST_ITEM_ADDED in _events(engine)


def test_add_to_playlist_requires_both_ids(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"id": "PLI1"}))
    result = run_add_to_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", video_id="", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_add_to_playlist_rejects_a_negative_position(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"id": "PLI1"}))
    result = run_add_to_playlist(
        deps=deps,
        channel="alpha",
        playlist_id="PL1",
        video_id="vid1",
        position=-1,
        actor=ACTOR,
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


# --------------------------------------------------------------------------- #
# reorder + remove (writes, 50 units)
# --------------------------------------------------------------------------- #


def test_reorder_playlist_item_forwards_the_full_snippet(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT(result={"id": "PLI1", "snippet": {"position": 0}})
    deps = make_deps(youtube=yt)
    result = run_reorder_playlist_item(
        deps=deps,
        channel="alpha",
        playlist_id="PL1",
        playlist_item_id="PLI1",
        video_id="vid1",
        position=0,
        actor=ACTOR,
    )

    assert isinstance(result, ToolResultSuccess)
    kwargs = yt.calls[0][1]
    assert kwargs["playlist_id"] == "PL1"
    assert kwargs["video_id"] == "vid1"
    assert kwargs["position"] == 0
    assert EventType.PLAYLIST_ITEM_MOVED in _events(engine)


def test_remove_from_playlist_audits_and_returns_the_item(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT(result=None)
    deps = make_deps(youtube=yt)
    result = run_remove_from_playlist(
        deps=deps, channel="alpha", playlist_item_id="PLI1", actor=ACTOR
    )

    assert isinstance(result, ToolResultSuccess)
    assert result.data["playlist_item_id"] == "PLI1"
    assert EventType.PLAYLIST_ITEM_REMOVED in _events(engine)


def test_remove_from_playlist_missing_credential_does_not_charge_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result=None), store=InMemoryTokenStore())
    result = run_remove_from_playlist(
        deps=deps, channel="alpha", playlist_item_id="PLI1", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    assert _quota_rows(engine) == 0
