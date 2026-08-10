from __future__ import annotations

import pytest

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.models.video import VideoMetadataPatch
from tubekit.services.metadata import run_update_metadata


@pytest.fixture
def spy_audit(monkeypatch):  # type: ignore[no-untyped-def]
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services.metadata.append_event",
        lambda engine, **kw: audited.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    return audited


class _FakeYT:
    def __init__(self, current_snippet: dict, current_status: dict, error: Exception | None = None) -> None:  # type: ignore[type-arg]
        self._snippet = current_snippet
        self._status = current_status
        self._error = error
        self.update_calls = 0
        self.last_snippet: dict = {}  # type: ignore[type-arg]
        self.last_status: dict = {}  # type: ignore[type-arg]

    def get_video_snippet(self, *, video_id: object) -> dict:  # type: ignore[type-arg]
        return {"snippet": self._snippet, "status": self._status}

    def update_video(self, *, video_id: object, snippet: dict, status: dict) -> dict:  # type: ignore[type-arg]
        self.update_calls += 1
        self.last_snippet = snippet
        self.last_status = status
        if self._error:
            raise self._error
        merged = {**self._snippet, **snippet}
        return {"snippet": merged, "status": {**self._status, **status}}


def test_update_metadata_diffs_before_after(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT({"title": "old", "description": "d", "tags": [], "categoryId": "10"},
                 {"privacyStatus": "private"})
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(title="new"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    fc = result.data["fields_changed"]
    assert fc["title"] == {"before": "old", "after": "new"}
    assert any(e["event_type"] == "video.metadata_updated" for e in spy_audit)


def test_update_metadata_patches_publication_defaults(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT(
        {"title": "t", "description": "d", "tags": [], "categoryId": "10",
         "defaultLanguage": "en"},
        {"privacyStatus": "private"},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(
            ai_disclosure=False, embeddable=True, license="youtube",
            default_language="es", default_audio_language="es",
        ),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_status["containsSyntheticMedia"] is False
    assert yt.last_status["embeddable"] is True
    assert yt.last_status["license"] == "youtube"
    # Patch value overrides the preserved current defaultLanguage.
    assert yt.last_snippet["defaultLanguage"] == "es"
    assert yt.last_snippet["defaultAudioLanguage"] == "es"


def test_update_metadata_preserves_status_fields_on_privacy_patch(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # videos.update replaces the whole status part: a privacy-only patch must
    # resend the current disclosure/embeddable/license or YouTube blanks them.
    yt = _FakeYT(
        {"title": "t", "description": "d", "tags": [], "categoryId": "10"},
        {"privacyStatus": "private", "selfDeclaredMadeForKids": False,
         "containsSyntheticMedia": False, "embeddable": True, "license": "youtube"},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(privacy_status="public"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_status["privacyStatus"] == "public"
    assert yt.last_status["containsSyntheticMedia"] is False
    assert yt.last_status["embeddable"] is True
    assert yt.last_status["license"] == "youtube"


def test_update_metadata_unknown_channel_is_validation_error(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT({"title": "ok", "description": "d", "tags": [], "categoryId": "10"},
                 {"privacyStatus": "private"})
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="ghost", video_id="vid",
        patch=VideoMetadataPatch(title="new"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_update_metadata_missing_credential_is_oauth_expired(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    from tubekit.oauth.in_memory import InMemoryTokenStore

    yt = _FakeYT({"title": "ok", "description": "d", "tags": [], "categoryId": "10"},
                 {"privacyStatus": "private"})
    deps = make_deps(youtube=yt, store=InMemoryTokenStore())
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(title="new"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED


def test_update_metadata_upstream_error_on_read(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    from tubekit.upstream.errors import UpstreamError

    # Force the read (get_video_snippet) to raise an upstream error.
    yt_read_fail = _FakeYT({"title": "ok"}, {})

    def _raise(*, video_id: object) -> dict:  # type: ignore[type-arg]
        raise UpstreamError(operation="youtube.videos.list", http_status=500, message="x")

    yt_read_fail.get_video_snippet = _raise  # type: ignore[method-assign]
    deps = make_deps(youtube=yt_read_fail)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(title="new"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR


def test_update_metadata_compliance_violation_on_post_patch(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYT({"title": "ok title", "description": "d", "tags": [], "categoryId": "10"},
                 {"privacyStatus": "private"})
    deps = make_deps(youtube=yt)
    # Patch the title to an empty string -> TITLE_EMPTY ERROR on post-patch metadata.
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(title=""), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.COMPLIANCE_VIOLATION
    assert yt.update_calls == 0


def test_update_metadata_preserves_untouched_snippet_fields(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # videos.update?part=snippet REPLACES the whole snippet. A title-only patch must
    # still resend the current description/tags/categoryId or YouTube blanks them.
    yt = _FakeYT(
        {"title": "old", "description": "keep me", "tags": ["a", "b"], "categoryId": "22"},
        {"privacyStatus": "public"},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(title="new"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_snippet["title"] == "new"
    assert yt.last_snippet["description"] == "keep me"
    assert yt.last_snippet["tags"] == ["a", "b"]
    assert yt.last_snippet["categoryId"] == "22"


def test_update_metadata_tags_only_patch_keeps_title_and_category(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # The reported failures: a patch without title/categoryId would 400, and a patch
    # without tags would null them. The merged snippet carries them through.
    yt = _FakeYT(
        {"title": "keep", "description": "d", "tags": ["x"], "categoryId": "27"},
        {"privacyStatus": "public"},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(tags=["x", "y"]), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_snippet["title"] == "keep"
    assert yt.last_snippet["categoryId"] == "27"
    assert yt.last_snippet["tags"] == ["x", "y"]
    # The audit diff still reports only the field the caller actually changed.
    assert set(result.data["fields_changed"]) == {"tags"}


def test_update_metadata_preserves_language_hints(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # Writable snippet fields tubekit does not model must survive a partial update.
    yt = _FakeYT(
        {"title": "t", "description": "d", "tags": [], "categoryId": "10",
         "defaultLanguage": "en", "defaultAudioLanguage": "en-US"},
        {"privacyStatus": "public"},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(description="new"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_snippet["defaultLanguage"] == "en"
    assert yt.last_snippet["defaultAudioLanguage"] == "en-US"


def test_update_metadata_status_only_patch_sends_no_snippet(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # A privacy-only change must not rewrite the snippet part at all.
    yt = _FakeYT(
        {"title": "t", "description": "d", "tags": ["a"], "categoryId": "10"},
        {"privacyStatus": "private"},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(privacy_status="public"), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_snippet == {}
    assert yt.last_status["privacyStatus"] == "public"


def test_update_metadata_status_merge_preserves_privacy(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # videos.update?part=status also replaces wholesale: a made_for_kids-only patch
    # must resend the current privacyStatus so it is not reset.
    yt = _FakeYT(
        {"title": "t", "description": "d", "tags": [], "categoryId": "10"},
        {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    )
    deps = make_deps(youtube=yt)
    result = run_update_metadata(
        deps=deps, channel="alpha", video_id="vid",
        patch=VideoMetadataPatch(made_for_kids=True), actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert yt.last_status["privacyStatus"] == "public"
    assert yt.last_status["selfDeclaredMadeForKids"] is True
    assert set(result.data["fields_changed"]) == {"selfDeclaredMadeForKids"}
