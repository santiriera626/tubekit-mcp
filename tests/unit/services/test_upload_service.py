from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.models.video import VideoMetadata
from tubekit.services.upload import run_upload


@pytest.fixture
def video_file(tmp_path: Path) -> Path:
    p = tmp_path / "v.mp4"
    p.write_bytes(b"fake-video-bytes")
    return p


@pytest.fixture
def spy_audit(monkeypatch):  # type: ignore[no-untyped-def]
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services.upload.append_event",
        lambda engine, **kw: audited.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    return audited


class _FakeYouTube:
    def __init__(self, video_id: str = "vid-OK") -> None:
        self.video_id = video_id
        self.insert_calls = 0
        self.last_notify_subscribers: bool | None = None
        self.last_snippet: dict[str, object] = {}
        self.last_status: dict[str, object] = {}

    def insert_video(
        self, *, snippet: dict[str, object], status: dict[str, object], media_path: object,
        notify_subscribers: bool = False,
    ) -> str:
        self.insert_calls += 1
        self.last_notify_subscribers = notify_subscribers
        self.last_snippet = snippet
        self.last_status = status
        return self.video_id


def test_happy_path_composes_all_layers(make_deps, good_metadata, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="batch-2026-05-29-track-01",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["video_id"] == "vid-OK"
    assert result.data["replay"] is False
    assert youtube.insert_calls == 1
    evt = next(e for e in spy_audit if e["event_type"] == "video.uploaded")
    assert "video_sha256" in evt["payload"]  # type: ignore[operator]
    assert evt["payload"]["idempotency_key"] == "batch-2026-05-29-track-01"  # type: ignore[index]


def test_upload_sends_synthetic_media_disclosure_explicitly(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    # ai_disclosure maps to status.containsSyntheticMedia and is ALWAYS sent
    # explicitly (an omitted field would leave the Studio question unanswered).
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    meta = good_metadata.model_copy(update={"ai_disclosure": False})
    run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=meta, idempotency_key="key-disclosure-false",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert youtube.last_status["containsSyntheticMedia"] is False

    run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="key-disclosure-true",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert youtube.last_status["containsSyntheticMedia"] is True


def test_upload_sends_publication_defaults_when_set(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    meta = good_metadata.model_copy(update={
        "default_language": "es",
        "default_audio_language": "es",
        "embeddable": True,
        "license": "youtube",
    })
    run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=meta, idempotency_key="key-defaults-set",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert youtube.last_snippet["defaultLanguage"] == "es"
    assert youtube.last_snippet["defaultAudioLanguage"] == "es"
    assert youtube.last_status["embeddable"] is True
    assert youtube.last_status["license"] == "youtube"


def test_upload_omits_publication_defaults_when_unset(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    # None means "not our call": the field is left out of the API body so
    # YouTube/channel defaults apply, rather than sending a guessed value.
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="key-defaults-unset",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert "defaultLanguage" not in youtube.last_snippet
    assert "defaultAudioLanguage" not in youtube.last_snippet
    assert "embeddable" not in youtube.last_status
    assert "license" not in youtube.last_status


def test_invalid_idempotency_key_fails_fast_with_validation_error(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, monkeypatch
) -> None:
    # A malformed key must return VALIDATION_ERROR (not a -32603 internal error) AND must
    # fail BEFORE hashing the (potentially multi-GB) file (audit finding #6).
    from tubekit.services._media import sha256_file as real_sha256

    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    calls = {"sha256": 0}

    def _spy(path: str) -> str:
        calls["sha256"] += 1
        return real_sha256(path)

    monkeypatch.setattr("tubekit.services.upload.sha256_file", _spy)
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="bad/key/has/slashes",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert youtube.insert_calls == 0
    assert calls["sha256"] == 0  # fail-fast: the file was never hashed


def test_notify_subscribers_is_forwarded_to_upstream(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    # notify_subscribers must reach insert_video, not be silently dropped (audit #7).
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="notify-key-01",
        privacy_status="private", notify_subscribers=True, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert youtube.last_notify_subscribers is True


def test_compliance_failure_aborts_before_upload(make_deps, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    bad = VideoMetadata(
        title="   ",  # TITLE_EMPTY -> ERROR -> not passed
        description="d",
        tags=[],
        ai_disclosure=True,
        made_for_kids=False,
        category_id="10",
    )
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=bad, idempotency_key="k-compliance", privacy_status="private",
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.COMPLIANCE_VIOLATION
    assert youtube.insert_calls == 0  # aborted before upstream


def test_idempotent_replay_returns_cached_without_reupload(make_deps, good_metadata, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    first = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="same-key",
        privacy_status="private", actor=("stdio", "local"),
    )
    second = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="same-key",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(second, ToolResultSuccess)
    assert second.data["replay"] is True
    assert second.data["video_id"] == first.data["video_id"]  # type: ignore[union-attr]
    assert youtube.insert_calls == 1  # NOT called again


def test_idempotency_conflict_on_different_video(make_deps, good_metadata, tmp_path, spy_audit) -> None:  # type: ignore[no-untyped-def]
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)
    file_a = tmp_path / "a.mp4"
    file_a.write_bytes(b"video-A")
    file_b = tmp_path / "b.mp4"
    file_b.write_bytes(b"video-B-different")
    run_upload(
        deps=deps, channel="alpha", video_path=str(file_a),
        metadata=good_metadata, idempotency_key="reused-key-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(file_b),
        metadata=good_metadata, idempotency_key="reused-key-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.IDEMPOTENCY_CONFLICT


def test_concurrent_same_key_winner_is_replayed_not_crashed(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    """H2: two same-key uploads race past the lookup (both miss), both insert
    upstream, then both reach store(). The loser's INSERT now no-ops (ON CONFLICT)
    instead of raising IntegrityError, and run_upload replays the WINNER's stored
    result rather than returning its own divergent envelope. Simulated
    deterministically: the fake upstream persists the winner row mid-flight
    (between our lookup and our store)."""
    import json as _json

    from tubekit.idempotency.ledger import store as _store
    from tubekit.services._media import sha256_file as _sha256

    sha = _sha256(str(video_file))

    class _RaceYouTube:
        def __init__(self) -> None:
            self.insert_calls = 0
            self.engine: Engine | None = None  # set after deps are built

        def insert_video(
            self, *, snippet: object, status: object, media_path: object,
            notify_subscribers: bool = False,
        ) -> str:
            self.insert_calls += 1
            assert self.engine is not None
            # A concurrent worker wins the race and persists its result BEFORE we
            # reach store() (step 7).
            _store(
                self.engine,
                channel_alias="alpha",
                idempotency_key="race-key-0001",
                video_sha256=sha,
                tool="upload_video",
                result_json=_json.dumps(
                    {"video_id": "winner-vid", "status_url": "x", "replay": False}
                ),
            )
            return "loser-vid"

    youtube = _RaceYouTube()
    deps = make_deps(youtube=youtube)
    youtube.engine = deps.engine
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="race-key-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    # Replays the winner's result, not the loser's divergent envelope:
    assert result.data["video_id"] == "winner-vid"
    assert result.data["replay"] is True


def test_concurrent_loser_with_a_different_sha_is_a_conflict_not_a_replay(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    """The untested sibling of the race above: the winner stored a DIFFERENT
    file under our key. Replaying the winner's envelope would tell this caller
    'your video is up' about someone else's upload; the post-store lookup must
    surface idempotency_conflict instead."""
    import json as _json

    from tubekit.idempotency.ledger import store as _store
    from tubekit.models.envelope import ToolResultFailure

    class _RaceYouTube:
        def __init__(self) -> None:
            self.engine: Engine | None = None

        def insert_video(
            self, *, snippet: object, status: object, media_path: object,
            notify_subscribers: bool = False,
        ) -> str:
            assert self.engine is not None
            _store(
                self.engine,
                channel_alias="alpha",
                idempotency_key="race-key-0002",
                video_sha256="ff" * 32,  # NOT this upload's file
                tool="upload_video",
                result_json=_json.dumps(
                    {"video_id": "winner-vid", "status_url": "x", "replay": False}
                ),
            )
            return "loser-vid"

    youtube = _RaceYouTube()
    deps = make_deps(youtube=youtube)
    youtube.engine = deps.engine
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="race-key-0002",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code.value == "idempotency_conflict"


def test_quota_exceeded_maps_to_error_and_skips_upload(make_deps, good_metadata, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    youtube = _FakeYouTube()
    # A channel with quota smaller than the upload cost (1600) can't pass:
    from tubekit.models.cfg import ChannelConfig

    small = ChannelConfig(
        alias="alpha", channel_id="UC1234567890", gcp_project_id="demo-project-prod",
        quota_per_day=100, oauth_scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    deps = make_deps(youtube=youtube, registry_channels={"alpha": small})
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="quota-key-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.QUOTA_EXCEEDED
    assert youtube.insert_calls == 0


def test_oauth_missing_credential_maps_to_oauth_expired(make_deps, good_metadata, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    from tubekit.oauth.in_memory import InMemoryTokenStore

    youtube = _FakeYouTube()
    empty_store = InMemoryTokenStore()  # no credential for this channel
    deps = make_deps(youtube=youtube, store=empty_store)
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="oauth-key-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    assert youtube.insert_calls == 0


def test_dead_oauth_grant_fails_before_quota_decrement(make_deps, good_metadata, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    """A stored-but-unrefreshable grant must fail the zero-quota OAuth pre-flight
    BEFORE the 1600-unit upload cost is reserved. A dead refresh token never
    reaches the metered Data API (it fails at Google's OAuth token endpoint), so
    charging quota would over-count the local ledger and throttle the channel
    early. Regression: the OAuth liveness probe (the same one
    check_oauth uses) now gates the upload ahead of check_and_decrement."""
    from sqlalchemy import text

    from tubekit.oauth.errors import ChannelOAuthExpired

    youtube = _FakeYouTube()

    def _dead_grant(alias: str) -> object:
        raise ChannelOAuthExpired(
            channel_alias=alias, token_fp="ab12cd34",
            last_refresh_attempt_at=0, upstream_error_message="invalid_grant",
        )

    deps = make_deps(youtube=youtube, credentials_for=_dead_grant)
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="dead-grant-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    assert youtube.insert_calls == 0  # never reached the upstream insert
    # The 1600-unit upload cost must NOT have been charged: with the pre-flight
    # ahead of quota, the bucket is never even seeded, so no upload_video charge
    # row exists in the ledger.
    with deps.engine.connect() as conn:
        charged = conn.execute(
            text("SELECT COUNT(*) FROM quota_ledger WHERE tool = 'upload_video'")
        ).scalar_one()
    assert charged == 0


def test_missing_video_file_maps_to_validation_error_with_ingest_suggestion(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    """A client-side path the server cannot read must NOT surface as a raw
    ENOENT/internal error: it maps to validation_error with a suggestion that
    teaches the ingest convention (remote server only sees its own disk)."""
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube, ingest_dir="/ingest")
    missing = tmp_path / "not-transferred" / "demo_video.mp4"
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(missing),
        metadata=good_metadata, idempotency_key="ingest-key-0001",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert result.error.details["video_path"] == str(missing)
    suggestion = result.error.details["suggestion"]
    assert "/ingest" in suggestion  # points at the configured ingest mount
    assert "demo_video.mp4" in suggestion  # concrete, copy-pasteable path
    assert youtube.insert_calls == 0


def test_missing_video_file_without_ingest_dir_still_suggests_server_side_path(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube)  # ingest_dir not configured
    missing = tmp_path / "nope.mp4"
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(missing),
        metadata=good_metadata, idempotency_key="ingest-key-0002",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert "server" in result.error.details["suggestion"].lower()
    assert youtube.insert_calls == 0


def test_unreadable_video_file_maps_to_validation_error(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    """A directory (EISDIR) — any OSError on read, not just ENOENT — maps to
    validation_error instead of leaking an internal error."""
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube, ingest_dir="/ingest")
    a_dir = tmp_path / "i-am-a-dir.mp4"
    a_dir.mkdir()
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(a_dir),
        metadata=good_metadata, idempotency_key="ingest-key-0003",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert youtube.insert_calls == 0


def test_upstream_failure_maps_to_upstream_error(make_deps, good_metadata, video_file, spy_audit) -> None:  # type: ignore[no-untyped-def]
    from tubekit.upstream.errors import UpstreamError

    class _Boom:
        insert_calls = 0

        def insert_video(
            self, *, snippet: object, status: object, media_path: object,
            notify_subscribers: bool = False,
        ) -> str:
            type(self).insert_calls += 1
            raise UpstreamError(
                operation="youtube.videos.insert", http_status=500, message="server error"
            )

    deps = make_deps(youtube=_Boom())
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="upstream-key-01",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR
    # No video.uploaded audit on failure:
    assert not any(e["event_type"] == "video.uploaded" for e in spy_audit)


def test_upload_upstream_failure_keeps_quota_charged(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    """Accepted over-count (audit #3, second half): the 1600-unit charge lands
    BEFORE videos.insert, so a transient upstream 5xx leaves the charge in the
    ledger — we deliberately do NOT refund it nor write a compensating entry. This
    pins that decision (documented in run_upload's module docstring; ADR #11)."""
    from sqlalchemy import text

    from tubekit.upstream.errors import UpstreamError

    class _Boom:
        def insert_video(
            self, *, snippet: object, status: object, media_path: object,
            notify_subscribers: bool = False,
        ) -> str:
            raise UpstreamError(
                operation="youtube.videos.insert", http_status=503, message="transient"
            )

    deps = make_deps(youtube=_Boom())
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="overcount-key-01",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR
    # Exactly one upload_video charge row, and no compensating (refund) entry.
    with deps.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT COUNT(*) FROM quota_ledger WHERE tool = 'upload_video'")
        ).scalar_one()
    assert rows == 1


# --- Ingest staging purge after a confirmed upload -------------
# The drop zone is transient staging: once videos.insert returns a video_id,
# YouTube holds the canonical copy and the multi-GB master is dead weight on the
# VPS disk. Age-based GC alone kept it for the whole retention window.


@pytest.fixture
def spy_purge_audit(monkeypatch):  # type: ignore[no-untyped-def]
    """The purge event is emitted from services._common, not services.upload, so
    it needs its own spy — spy_audit only patches the upload module."""
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services._common.append_event",
        lambda engine, **kw: audited.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    return audited


def test_successful_upload_purges_the_source_file_from_the_ingest_dir(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    media = ingest / "master.mp4"
    media.write_bytes(b"fake-video-bytes")

    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(media),
        metadata=good_metadata, idempotency_key="purge-key-01",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert not media.exists(), "a confirmed upload must reclaim its staging file"
    assert result.data["ingest_purged"] is True


def test_purge_is_audited_with_the_reclaimed_size(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit, spy_purge_audit
) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    media = ingest / "master.mp4"
    media.write_bytes(b"0123456789")

    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    run_upload(
        deps=deps, channel="alpha", video_path=str(media),
        metadata=good_metadata, idempotency_key="purge-key-02",
        privacy_status="private", actor=("stdio", "local"),
    )

    purges = [e for e in spy_purge_audit if str(e["event_type"]).endswith("file_purged")]
    assert len(purges) == 1
    assert purges[0]["payload"]["freed_bytes"] == 10
    assert purges[0]["payload"]["reason"] == "purged"


def test_upload_does_not_purge_a_path_outside_the_ingest_dir(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    outsider = tmp_path / "not-staging.mp4"
    outsider.write_bytes(b"fake-video-bytes")

    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(outsider),
        metadata=good_metadata, idempotency_key="purge-key-03",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert outsider.exists(), "only files inside the ingest dir are the server's to reclaim"
    assert result.data["ingest_purged"] is False


def test_upload_without_ingest_dir_purges_nothing(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    deps = make_deps(youtube=_FakeYouTube())  # ingest_dir not configured
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="purge-key-04",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert video_file.exists()
    assert result.data["ingest_purged"] is False


def test_purge_can_be_disabled(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    media = ingest / "master.mp4"
    media.write_bytes(b"fake-video-bytes")

    deps = make_deps(
        youtube=_FakeYouTube(), ingest_dir=str(ingest), ingest_purge_after_upload=False
    )
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(media),
        metadata=good_metadata, idempotency_key="purge-key-05",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert media.exists(), "operators must be able to opt out of automatic deletion"
    assert result.data["ingest_purged"] is False


def test_replayed_upload_does_not_purge_again(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    """A replay returns the cached envelope without re-uploading, so it must not
    delete a fresh file that happens to share the name of an already-purged one."""
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    media = ingest / "master.mp4"
    media.write_bytes(b"fake-video-bytes")

    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    run_upload(
        deps=deps, channel="alpha", video_path=str(media),
        metadata=good_metadata, idempotency_key="purge-key-06",
        privacy_status="private", actor=("stdio", "local"),
    )
    assert not media.exists()

    media.write_bytes(b"fake-video-bytes")  # same bytes -> same sha256 -> replay
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(media),
        metadata=good_metadata, idempotency_key="purge-key-06",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert result.data["replay"] is True
    assert media.exists(), "a replay uploaded nothing; it must not delete anything"


def test_purge_failure_does_not_fail_the_upload(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit, spy_purge_audit, monkeypatch
) -> None:
    """The video is already on YouTube by then — a disk problem must not turn a
    successful upload into an error envelope.

    The delete failure is injected instead of provoked with a read-only parent:
    CI runs as root, and root ignores directory permission bits.
    """
    import os

    ingest = tmp_path / "ingest"
    ingest.mkdir()
    media = ingest / "master.mp4"
    media.write_bytes(b"fake-video-bytes")

    def _eacces(_path: str) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "remove", _eacces)

    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(media),
        metadata=good_metadata, idempotency_key="purge-key-07",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert result.data["video_id"] == "vid-OK"
    assert result.data["ingest_purged"] is False
    assert media.exists()
    purges = [e for e in spy_purge_audit if str(e["event_type"]).endswith("file_purged")]
    assert purges and purges[0]["payload"]["reason"].startswith("failed:")


# --- Filesystem containment for HTTP callers (audit 2026-07-31 #2) ----------
#
# A token's scope authorizes a (channel, tool) pair and nothing else, yet
# `video_path` was opened verbatim: a token valid for one channel and one tool
# could name /data/master.key or /data/state.db and have the server hash it —
# the bytes then travel to YouTube inside videos.insert — or probe the
# filesystem path by path through the ENOENT/EACCES/EISDIR wording of the
# error. The asymmetry was the tell: DELETING already fenced itself with
# realpath containment (purge_ingest_file), READING did not.
#
# The boundary is the HTTP transport, not the mere presence of an ingest dir:
# over stdio the caller already owns the process, and uploading from an
# arbitrary local path is the point of the local workflow.


@pytest.fixture
def outside_file(tmp_path: Path) -> Path:
    secret = tmp_path / "master.key"
    secret.write_bytes(b"fake-video-bytes")  # readable, hashable, not ours to read
    return secret


def _ingest_dir(tmp_path: Path) -> Path:
    d = tmp_path / "ingest"
    d.mkdir(exist_ok=True)
    return d


def test_http_token_cannot_upload_a_path_outside_the_ingest_dir(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, outside_file, spy_audit
) -> None:
    youtube = _FakeYouTube()
    deps = make_deps(youtube=youtube, ingest_dir=str(_ingest_dir(tmp_path)))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(outside_file),
        metadata=good_metadata, idempotency_key="contain-01",
        privacy_status="private", actor=("http_token", "tok-1"),
    )

    assert isinstance(result, ToolResultFailure)
    assert result.error.code == ErrorCode.VALIDATION_ERROR
    # Refused BEFORE the file was read, so neither its bytes nor its hash left.
    assert youtube.insert_calls == 0


def test_http_token_uploads_normally_from_inside_the_ingest_dir(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, spy_audit
) -> None:
    ingest = _ingest_dir(tmp_path)
    staged = ingest / "cabin.mp4"
    staged.write_bytes(b"fake-video-bytes")
    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(staged),
        metadata=good_metadata, idempotency_key="contain-02",
        privacy_status="private", actor=("http_token", "tok-1"),
    )

    assert isinstance(result, ToolResultSuccess)


def test_stdio_caller_keeps_uploading_from_anywhere(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, outside_file, spy_audit
) -> None:
    # The local workflow is exactly this: point at a file on your own disk. The
    # caller already owns the process, so there is no privilege to escalate.
    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(_ingest_dir(tmp_path)))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(outside_file),
        metadata=good_metadata, idempotency_key="contain-03",
        privacy_status="private", actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)


def test_http_token_without_an_ingest_dir_is_unchanged(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, video_file, spy_audit
) -> None:
    # A deployment with no ingest mount has no boundary to enforce; refusing
    # everything would break it outright. Documented as the deployment's own
    # decision rather than half-enforced in silence.
    deps = make_deps(youtube=_FakeYouTube())
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(video_file),
        metadata=good_metadata, idempotency_key="contain-04",
        privacy_status="private", actor=("http_token", "tok-1"),
    )

    assert isinstance(result, ToolResultSuccess)


def test_symlink_inside_the_ingest_dir_cannot_escape_it(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, outside_file, spy_audit
) -> None:
    # Containment is decided on the REALPATH, so a symlink planted in the drop
    # zone (which the brokered PUT can write to) cannot point back out.
    ingest = _ingest_dir(tmp_path)
    link = ingest / "innocent.mp4"
    link.symlink_to(outside_file)
    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    result = run_upload(
        deps=deps, channel="alpha", video_path=str(link),
        metadata=good_metadata, idempotency_key="contain-05",
        privacy_status="private", actor=("http_token", "tok-1"),
    )

    assert isinstance(result, ToolResultFailure)
    assert result.error.code == ErrorCode.VALIDATION_ERROR


def test_dotdot_traversal_out_of_the_ingest_dir_is_refused(  # type: ignore[no-untyped-def]
    make_deps, good_metadata, tmp_path, outside_file, spy_audit
) -> None:
    ingest = _ingest_dir(tmp_path)
    traversal = str(ingest / ".." / outside_file.name)
    deps = make_deps(youtube=_FakeYouTube(), ingest_dir=str(ingest))
    result = run_upload(
        deps=deps, channel="alpha", video_path=traversal,
        metadata=good_metadata, idempotency_key="contain-06",
        privacy_status="private", actor=("http_token", "tok-1"),
    )

    assert isinstance(result, ToolResultFailure)
    assert result.error.code == ErrorCode.VALIDATION_ERROR
