"""run_update_playlist: a partial patch must NOT erase what it doesn't touch.

`playlists.update` REPLACES every part it receives, just like `videos.update` in
the metadata service. A title-only patch that sends `snippet` without
`description` leaves the description EMPTY on YouTube — and a playlist
description is packaging work, not just any field. That's why the service
reads the current state and merges before writing, and why the first test in
this file is exactly that.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from tubekit.audit.events import EventType
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.services.playlists import run_update_playlist
from tubekit.upstream.errors import NotFound, UpstreamError

ACTOR = ("stdio", "local")

_ACTUAL = {
    "id": "PL1",
    "snippet": {"title": "Old title", "description": "Long packaging description."},
    "status": {"privacyStatus": "public"},
}


class _FakeYT:
    def __init__(self, *, actual: Any = None, error: Exception | None = None) -> None:
        self._actual = actual if actual is not None else _ACTUAL
        self._error = error
        self.update_kwargs: dict[str, Any] | None = None
        self.get_calls = 0

    def get_playlist(self, **_kw: Any) -> Any:
        self.get_calls += 1
        if self._error is not None:
            raise self._error
        return self._actual

    def update_playlist(self, **kw: Any) -> Any:
        self.update_kwargs = kw
        if self._error is not None:
            raise self._error
        return {
            "id": kw["playlist_id"],
            "snippet": {"title": kw["title"], "description": kw["description"]},
            "status": {"privacyStatus": kw["privacy_status"]},
        }


def _events(engine: Any) -> list[str]:
    with engine.connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT event_type FROM audit_events"))]


def _quota_rows(engine: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar() or 0)


def test_changing_only_the_title_preserves_description_and_privacy(make_deps) -> None:  # type: ignore[no-untyped-def]
    """THE test for this service: without merging, YouTube would empty the description."""
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="New title", actor=ACTOR
    )

    assert isinstance(result, ToolResultSuccess)
    assert yt.update_kwargs is not None
    assert yt.update_kwargs["title"] == "New title"
    assert yt.update_kwargs["description"] == "Long packaging description."
    assert yt.update_kwargs["privacy_status"] == "public"


def test_changing_only_privacy_preserves_title_and_description(make_deps) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    run_update_playlist(
        deps=deps,
        channel="alpha",
        playlist_id="PL1",
        privacy_status="private",
        actor=ACTOR,
    )
    assert yt.update_kwargs is not None
    assert yt.update_kwargs["title"] == "Old title"
    assert yt.update_kwargs["description"] == "Long packaging description."
    assert yt.update_kwargs["privacy_status"] == "private"


def test_an_explicit_empty_description_is_respected(make_deps) -> None:  # type: ignore[no-untyped-def]
    """Deliberately clearing it must be possible: `""` is a value, not "leave
    untouched". What distinguishes the two cases is `None`."""
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", description="", actor=ACTOR
    )
    assert yt.update_kwargs is not None
    assert yt.update_kwargs["description"] == ""
    assert yt.update_kwargs["title"] == "Old title"


def test_returns_the_fields_that_changed(make_deps) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="New title", actor=ACTOR
    )
    assert isinstance(result, ToolResultSuccess)
    changes = result.data["fields_changed"]
    assert changes["title"] == {"before": "Old title", "after": "New title"}
    assert "description" not in changes  # unchanged -> not reported


def test_audits_the_change(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT())
    run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="Other", actor=ACTOR
    )
    assert EventType.PLAYLIST_UPDATED in _events(engine)


def test_no_fields_at_all_is_validation_error_and_spends_no_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    result = run_update_playlist(deps=deps, channel="alpha", playlist_id="PL1", actor=ACTOR)
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert yt.get_calls == 0
    assert _quota_rows(engine) == 0


def test_blank_title_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    """YouTube documents `playlistTitleRequired`: a blank title isn't a patch,
    it's a deletion of the resource's only mandatory field."""
    deps = make_deps(youtube=_FakeYT())
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="   ", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_invalid_privacy_status_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT())
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", privacy_status="secret-ish", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_missing_credential_spends_no_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(), store=InMemoryTokenStore())
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="X", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    assert _quota_rows(engine) == 0


def test_missing_playlist_arrives_as_not_found(make_deps) -> None:  # type: ignore[no-untyped-def]
    """`to_tool_error` maps by exception TYPE, not by http_status: the client
    raises `NotFound` (an UpstreamError subclass) and that's what must be
    simulated here — a generic UpstreamError with status 404 would come out as
    upstream_error."""
    deps = make_deps(
        youtube=_FakeYT(
            error=NotFound(operation="youtube.playlists.list", resource="playlist nope")
        )
    )
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="nope", title="X", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.NOT_FOUND


def test_generic_upstream_error_on_write(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(
        youtube=_FakeYT(
            error=UpstreamError(
                operation="youtube.playlists.update", http_status=500, message="boom"
            )
        )
    )
    result = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="X", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR
