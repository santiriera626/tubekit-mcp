"""The limits YouTube actually publishes for a playlist.

These numbers don't come from the Data API reference —which doesn't mention
them— but from YouTube's help article, "Manage playlists in YouTube Studio"
(https://support.google.com/youtube/answer/10232933):

  "Playlist titles have a character limit of 150 characters"
  "Playlist descriptions have a limit of 5,000 characters"
  and neither title nor description may contain "<", ">" or the U+2028 line
  separator.

They're validated locally for the same reason as `playlistTitleRequired`:
paying 50 units for Google to answer with a 400 is quota burned that never
comes back.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services.playlists import (
    MAX_DESCRIPTION,
    MAX_TITLE,
    run_create_playlist,
    run_update_playlist,
)

ACTOR = ("stdio", "local")


class _FakeYT:
    def __init__(self) -> None:
        self.calls = 0

    def create_playlist(self, **_kw: Any) -> dict[str, Any]:
        self.calls += 1
        return {"id": "PLnew"}

    def get_playlist(self, **_kw: Any) -> dict[str, Any]:
        self.calls += 1
        return {
            "id": "PL1",
            "snippet": {"title": "T", "description": "D"},
            "status": {"privacyStatus": "public"},
        }

    def update_playlist(self, **_kw: Any) -> dict[str, Any]:
        self.calls += 1
        return {"id": "PL1"}


def _quota_rows(engine: Any) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar() or 0)


def test_the_limits_are_the_ones_youtube_publishes() -> None:
    assert MAX_TITLE == 150
    assert MAX_DESCRIPTION == 5000


def test_title_of_151_fails_without_spending_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    result = run_create_playlist(
        deps=deps, channel="alpha", title="x" * 151, actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert yt.calls == 0
    assert _quota_rows(engine) == 0


def test_title_of_exactly_150_passes(make_deps) -> None:  # type: ignore[no-untyped-def]
    """The cap is inclusive: 150 passes, 151 doesn't. An off-by-one here would
    block legitimate titles, which is worse than letting through one that
    Google would reject."""
    deps = make_deps(youtube=_FakeYT())
    result = run_create_playlist(
        deps=deps, channel="alpha", title="x" * 150, actor=ACTOR
    )
    assert isinstance(result, ToolResultSuccess)


def test_description_of_5001_fails(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT())
    result = run_create_playlist(
        deps=deps, channel="alpha", title="T", description="x" * 5001, actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_description_of_exactly_5000_passes(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT())
    result = run_create_playlist(
        deps=deps, channel="alpha", title="T", description="x" * 5000, actor=ACTOR
    )
    assert isinstance(result, ToolResultSuccess)


def test_forbidden_characters_are_rejected(make_deps) -> None:  # type: ignore[no-untyped-def]
    """`<`, `>` and U+2028 are banned by YouTube in both title AND description."""
    deps = make_deps(youtube=_FakeYT())
    # U+2028 goes in as an ESCAPE, never literal: in the source it's invisible
    # and the first formatter or copy-paste that touches this file can eat it
    # without anyone noticing.
    for field, bad_value in (
        ("title", "Test <Value>"),
        ("title", "Test\u2028Value"),
        ("description", "line1\u2028line2"),
        ("description", "a loose <tag>"),
    ):
        kwargs: dict[str, Any] = {"title": "OK"}
        kwargs[field] = bad_value
        result = run_create_playlist(deps=deps, channel="alpha", actor=ACTOR, **kwargs)
        assert isinstance(result, ToolResultFailure), (field, bad_value)
        assert result.error.code is ErrorCode.VALIDATION_ERROR, (field, bad_value)


def test_a_normal_title_with_emoji_and_em_dash_still_passes(make_deps) -> None:  # type: ignore[no-untyped-def]
    """The filter is a DENY-list of forbidden characters, not an allow-list:
    emoji and the em dash are legitimate and appear in real channel titles."""
    deps = make_deps(youtube=_FakeYT())
    result = run_create_playlist(
        deps=deps,
        channel="alpha",
        title="Sample Playlist Title 🌙 With Emoji & An Em Dash — No Repeats",
        actor=ACTOR,
    )
    assert isinstance(result, ToolResultSuccess)


def test_update_playlist_applies_the_same_limits(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    """A gate that only covers creation leaves the door right next to it open."""
    yt = _FakeYT()
    deps = make_deps(youtube=yt)
    too_long = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", title="x" * 151, actor=ACTOR
    )
    assert isinstance(too_long, ToolResultFailure)
    assert too_long.error.code is ErrorCode.VALIDATION_ERROR

    forbidden = run_update_playlist(
        deps=deps, channel="alpha", playlist_id="PL1", description="a\u2028b", actor=ACTOR
    )
    assert isinstance(forbidden, ToolResultFailure)
    assert forbidden.error.code is ErrorCode.VALIDATION_ERROR

    assert yt.calls == 0
    assert _quota_rows(engine) == 0
