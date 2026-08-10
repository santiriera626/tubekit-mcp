from __future__ import annotations

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services.status import run_get_video_status


class _FakeYT:
    def __init__(self, status: dict | None = None, error: Exception | None = None) -> None:  # type: ignore[type-arg]
        self._status = status
        self._error = error

    def get_video_status(self, *, video_id: object) -> dict:  # type: ignore[type-arg]
        if self._error:
            raise self._error
        return self._status  # type: ignore[return-value]


def test_get_video_status_success(make_deps) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT(status={
        "uploadStatus": "processed",
        "privacyStatus": "private",
        "license": "youtube",
    })
    deps = make_deps(youtube=yt)
    result = run_get_video_status(
        deps=deps, channel="alpha", video_id="vid", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["upload_status"] == "processed"
    assert result.data["privacy_status"] == "private"


def test_get_video_status_reports_distinct_processing_status(make_deps) -> None:  # type: ignore[no-untyped-def]
    # H3: processing_status must come from processingDetails.processingStatus
    # (surfaced by the client as "processingStatus"), NOT be a copy of uploadStatus.
    yt = _FakeYT(status={
        "uploadStatus": "uploaded",
        "processingStatus": "processing",
        "privacyStatus": "private",
        "license": "youtube",
    })
    deps = make_deps(youtube=yt)
    result = run_get_video_status(
        deps=deps, channel="alpha", video_id="vid", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["upload_status"] == "uploaded"
    # The genuine processing phase, distinct from the upload status (not a duplicate):
    assert result.data["processing_status"] == "processing"


def test_get_video_status_unknown_channel_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT(status={}))
    result = run_get_video_status(
        deps=deps, channel="ghost", video_id="vid", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_get_video_status_missing_credential_is_oauth_expired(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(youtube=_FakeYT(status={"uploadStatus": "processed"}), store=InMemoryTokenStore())
    result = run_get_video_status(
        deps=deps, channel="alpha", video_id="vid", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED


def test_get_video_status_missing_credential_does_not_charge_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    """OAuth pre-flight precedes the quota decrement (audit #3): a missing
    credential leaves quota_ledger untouched."""
    from sqlalchemy import text

    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(youtube=_FakeYT(status={"uploadStatus": "processed"}), store=InMemoryTokenStore())
    result = run_get_video_status(
        deps=deps, channel="alpha", video_id="vid", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar() == 0


def test_get_video_status_not_found(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.upstream.errors import NotFound

    yt = _FakeYT(error=NotFound(operation="youtube.videos.list", resource="vid"))
    deps = make_deps(youtube=yt)
    result = run_get_video_status(
        deps=deps, channel="alpha", video_id="missing", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.NOT_FOUND
