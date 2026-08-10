from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services.thumbnail import run_set_thumbnail


@pytest.fixture
def thumb(tmp_path: Path) -> Path:
    p = tmp_path / "t.png"
    p.write_bytes(b"thumb-bytes")
    return p


@pytest.fixture
def spy_audit(monkeypatch):  # type: ignore[no-untyped-def]
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services.thumbnail.append_event",
        lambda engine, **kw: audited.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    return audited


class _FakeYT:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error
        self.calls = 0

    def set_thumbnail(self, *, video_id: object, thumbnail_path: object) -> None:
        self.calls += 1
        if self._error:
            raise self._error


def test_set_thumbnail_success(make_deps, thumb, spy_audit) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT())
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(thumb),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert "thumbnail_sha256" in result.data
    assert any(e["event_type"] == "video.thumbnail_set" for e in spy_audit)


def test_set_thumbnail_unknown_channel_is_validation_error(make_deps, thumb, spy_audit) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(youtube=_FakeYT())
    result = run_set_thumbnail(
        deps=deps, channel="ghost", video_id="vid", thumbnail_path=str(thumb),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_set_thumbnail_missing_credential_is_oauth_expired(make_deps, thumb, spy_audit) -> None:  # type: ignore[no-untyped-def]
    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(youtube=_FakeYT(), store=InMemoryTokenStore())
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(thumb),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED


def test_set_thumbnail_missing_credential_does_not_charge_quota(  # type: ignore[no-untyped-def]
    make_deps, thumb, spy_audit, engine
) -> None:
    """A dead grant must fail the OAuth pre-flight BEFORE the 50-unit Data-v3
    charge (audit #3): no quota_ledger row when the credential is missing."""
    from tubekit.oauth.in_memory import InMemoryTokenStore

    yt = _FakeYT()
    deps = make_deps(youtube=yt, store=InMemoryTokenStore())
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(thumb),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
    with engine.connect() as conn:
        charged = conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar()
    assert charged == 0
    assert yt.calls == 0


def test_set_thumbnail_not_found(make_deps, thumb, spy_audit) -> None:  # type: ignore[no-untyped-def]
    from tubekit.upstream.errors import NotFound

    deps = make_deps(
        youtube=_FakeYT(error=NotFound(operation="youtube.thumbnails.set", resource="vid"))
    )
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="missing", thumbnail_path=str(thumb),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.NOT_FOUND


def test_set_thumbnail_unreadable_path_is_validation_error_with_suggestion(  # type: ignore[no-untyped-def]
    make_deps, spy_audit, tmp_path
) -> None:
    """A client-local thumbnail_path the server cannot read must map to
    validation_error with the ingest suggestion, not a raw OSError (mirror of
    upload_video). The upstream call must not run."""
    yt = _FakeYT()
    deps = make_deps(youtube=yt, ingest_dir="/ingest")
    missing = tmp_path / "not-transferred" / "cover.png"
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(missing),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert result.error.details["thumbnail_path"] == str(missing)
    suggestion = result.error.details["suggestion"]
    assert "/ingest" in suggestion  # points at the configured ingest mount
    assert "cover.png" in suggestion  # concrete, copy-pasteable path
    assert yt.calls == 0  # upstream never reached


def test_set_thumbnail_unreadable_path_does_not_charge_quota(  # type: ignore[no-untyped-def]
    make_deps, spy_audit, tmp_path, engine
) -> None:
    """The 50-unit Data-v3 charge must not be burned on a path the server cannot
    read: the file check now precedes check_and_decrement, so no quota_ledger row
    is written when the thumbnail is unreadable."""
    yt = _FakeYT()
    deps = make_deps(youtube=yt, ingest_dir="/ingest")
    a_dir = tmp_path / "i-am-a-dir.png"
    a_dir.mkdir()  # EISDIR on read — any OSError, not just ENOENT
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(a_dir),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    with engine.connect() as conn:
        charged = conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar()
    assert charged == 0
    assert yt.calls == 0


def test_set_thumbnail_unreadable_path_without_ingest_dir_suggests_server_side(  # type: ignore[no-untyped-def]
    make_deps, spy_audit, tmp_path
) -> None:
    yt = _FakeYT()
    deps = make_deps(youtube=yt)  # ingest_dir not configured
    missing = tmp_path / "nope.png"
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(missing),
        actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert "server" in result.error.details["suggestion"].lower()
    assert yt.calls == 0


# --- Ingest staging purge after a confirmed set_thumbnail ------


@pytest.fixture
def spy_purge_audit(monkeypatch):  # type: ignore[no-untyped-def]
    """The purge event comes from services._common, not services.thumbnail."""
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services._common.append_event",
        lambda engine, **kw: audited.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    return audited


def test_successful_set_thumbnail_purges_the_source_file(  # type: ignore[no-untyped-def]
    make_deps, spy_audit, spy_purge_audit, tmp_path
) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    thumb = ingest / "thumb.png"
    thumb.write_bytes(b"png-bytes")

    deps = make_deps(youtube=_FakeYT(), ingest_dir=str(ingest))
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(thumb),
        actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert not thumb.exists()
    assert result.data["ingest_purged"] is True


def test_set_thumbnail_does_not_purge_outside_the_ingest_dir(  # type: ignore[no-untyped-def]
    make_deps, spy_audit, spy_purge_audit, tmp_path
) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    outsider = tmp_path / "brand-asset.png"
    outsider.write_bytes(b"png-bytes")

    deps = make_deps(youtube=_FakeYT(), ingest_dir=str(ingest))
    result = run_set_thumbnail(
        deps=deps, channel="alpha", video_id="vid", thumbnail_path=str(outsider),
        actor=("stdio", "local"),
    )

    assert isinstance(result, ToolResultSuccess)
    assert outsider.exists(), "a reusable brand asset outside staging must survive"
    assert result.data["ingest_purged"] is False
