from __future__ import annotations

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services.listing import run_list_my_videos


class _FakeYT:
    def __init__(self, result: dict | None = None, error: Exception | None = None) -> None:  # type: ignore[type-arg]
        self._result = result
        self._error = error

    def list_videos(self, *, page_size: object, page_token: object) -> dict:  # type: ignore[type-arg]
        if self._error:
            raise self._error
        return self._result  # type: ignore[return-value]


def test_list_my_videos_maps_items(make_deps) -> None:  # type: ignore[no-untyped-def]
    payload = {
        "items": [
            {
                "id": "vid1",
                "snippet": {"title": "T1", "publishedAt": "2026-05-01T00:00:00Z"},
                "status": {"privacyStatus": "public"},
            }
        ],
        "nextPageToken": "NEXT",
    }
    deps = make_deps(youtube=_FakeYT(result=payload))
    result = run_list_my_videos(
        deps=deps, channel="alpha", page_size=50, page_token=None, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["items"][0] == {
        "video_id": "vid1",
        "title": "T1",
        "published_at": "2026-05-01T00:00:00Z",
        "privacy_status": "public",
    }
    assert result.data["next_page_token"] == "NEXT"


def test_list_my_videos_unknown_channel_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"items": []}))
    result = run_list_my_videos(
        deps=deps, channel="ghost", page_size=10, page_token=None, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_list_my_videos_missing_credential_is_oauth_expired(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(youtube=_FakeYT(result={"items": []}), store=InMemoryTokenStore())
    result = run_list_my_videos(
        deps=deps, channel="alpha", page_size=10, page_token=None, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED


def test_list_my_videos_missing_credential_does_not_charge_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    """OAuth pre-flight precedes the quota decrement (audit #3): a missing
    credential leaves quota_ledger untouched."""
    from sqlalchemy import text

    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(youtube=_FakeYT(result={"items": []}), store=InMemoryTokenStore())
    result = run_list_my_videos(
        deps=deps, channel="alpha", page_size=10, page_token=None, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar() == 0


def test_list_my_videos_upstream_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.upstream.errors import UpstreamError

    deps = make_deps(
        youtube=_FakeYT(
            error=UpstreamError(operation="youtube.videos.list", http_status=500, message="boom")
        )
    )
    result = run_list_my_videos(
        deps=deps, channel="alpha", page_size=10, page_token=None, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR


def test_list_my_videos_rejects_page_size_before_charging_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    """The bound is a precondition, so it runs before anything is spent.

    It used to live in the tool wrapper, one layer above every other
    precondition, which left the service itself accepting any page size a
    non-MCP caller handed it. The envelope asserted here is the one that
    wrapper already returned — moving the check must not move the payload.
    """
    from sqlalchemy import text

    deps = make_deps(youtube=_FakeYT(result={"items": []}))
    for bad in (0, 51, -1):
        result = run_list_my_videos(
            deps=deps, channel="alpha", page_size=bad, page_token=None,
            actor=("stdio", "local"),
        )
        assert isinstance(result, ToolResultFailure), bad
        assert result.error.code is ErrorCode.VALIDATION_ERROR
        assert result.error.message == "page_size must be between 1 and 50"
        assert result.error.details == {"field": "page_size", "value": bad}

    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar() == 0


def test_list_my_videos_accepts_the_inclusive_bounds(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(result={"items": []}))
    for good in (1, 50):
        result = run_list_my_videos(
            deps=deps, channel="alpha", page_size=good, page_token=None,
            actor=("stdio", "local"),
        )
        assert isinstance(result, ToolResultSuccess), good
