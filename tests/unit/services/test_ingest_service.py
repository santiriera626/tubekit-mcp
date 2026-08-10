from __future__ import annotations

import pytest

from tubekit import clock
from tubekit.ingest import ledger
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services.deps import IngestUploadConfig
from tubekit.services.ingest import run_request_ingest_upload

_SHA = "ab" * 32
_CFG = IngestUploadConfig(
    url_base="https://tubekit.example.com",
    ttl_seconds=3600,
    max_bytes=21_474_836_480,
)


@pytest.fixture
def spy_audit(monkeypatch):  # type: ignore[no-untyped-def]
    audited: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services.ingest.append_event",
        lambda engine, **kw: audited.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    return audited


def test_happy_path_issues_one_time_url(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=_CFG)
    result = run_request_ingest_upload(
        deps=deps,
        channel="alpha",
        filename="demo_video.mp4",
        size_bytes=5_400_000_000,
        sha256=_SHA,
        actor=("http_token", "tok-demo"),
    )
    assert isinstance(result, ToolResultSuccess)
    data = result.data
    assert data["method"] == "PUT"
    assert data["upload_url"].startswith("https://tubekit.example.com/ingest/ing_")
    assert data["video_path"] == "/ingest/demo_video.mp4"
    assert data["size_bytes"] == 5_400_000_000
    assert data["sha256"] == _SHA
    assert isinstance(data["expires_at_unix"], int)
    assert data["upload_url"] in data["curl_command"]
    assert "Authorization: Bearer" in data["curl_command"]
    # Filename is single-quoted in the curl recipe (defensive: shell-safe even if
    # the issuance regex is ever relaxed to allow shell metacharacters).
    assert "-T 'demo_video.mp4'" in data["curl_command"]
    # Machine-readable resume hint so the agent can resume without parsing prose.
    hint = data["resume_hint"]
    assert hint["method"] == "HEAD"
    assert hint["url"] == data["upload_url"]
    assert hint["offset_header"] == "X-Ingest-Offset"

    # The row is persisted pending, addressable by the plain token in the URL.
    plain_token = data["upload_url"].rsplit("/", 1)[1]
    rec = ledger.lookup(deps.engine, plain_token=plain_token)
    assert rec is not None
    assert rec.status == "pending"
    assert rec.channel_alias == "alpha"
    assert rec.filename == "demo_video.mp4"

    # Audit: requested event carries the token_id, never the plain token.
    evt = next(e for e in spy_audit if e["event_type"] == "ingest.upload_requested")
    assert evt["payload"]["token_id"] == rec.token_id  # type: ignore[index]
    assert plain_token not in str(evt)


def test_unknown_channel_maps_to_validation_error(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=_CFG)
    result = run_request_ingest_upload(
        deps=deps, channel="nope", filename="v.mp4", size_bytes=10,
        sha256=_SHA, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


@pytest.mark.parametrize(
    "filename",
    ["../etc/passwd", "a/b.mp4", ".hidden.mp4", "", "-leading-dash.mp4", "sp ace.mp4"],
)
def test_unsafe_filename_maps_to_validation_error(make_deps, spy_audit, filename) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=_CFG)
    result = run_request_ingest_upload(
        deps=deps, channel="alpha", filename=filename, size_bytes=10,
        sha256=_SHA, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert "filename" in result.error.message


def test_oversize_maps_to_validation_error_with_limit(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=_CFG)
    result = run_request_ingest_upload(
        deps=deps, channel="alpha", filename="v.mp4",
        size_bytes=_CFG.max_bytes + 1, sha256=_SHA, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert result.error.details["max_bytes"] == _CFG.max_bytes


@pytest.mark.parametrize("size_bytes", [0, -5])
def test_nonpositive_size_maps_to_validation_error(make_deps, spy_audit, size_bytes) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=_CFG)
    result = run_request_ingest_upload(
        deps=deps, channel="alpha", filename="v.mp4", size_bytes=size_bytes,
        sha256=_SHA, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


@pytest.mark.parametrize("sha", ["xyz", "AB" * 32, "ab" * 31, ""])
def test_malformed_sha256_maps_to_validation_error(make_deps, spy_audit, sha) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=_CFG)
    result = run_request_ingest_upload(
        deps=deps, channel="alpha", filename="v.mp4", size_bytes=10,
        sha256=sha, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert "sha256" in result.error.message


def test_pending_cap_reached_maps_to_precondition_failed(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    # Disk-exhaustion guard (audit #4): a scoped token must not be able to mint
    # unbounded pending uploads (each PUT can stage up to size_bytes on disk).
    cfg = IngestUploadConfig(
        url_base="https://tubekit.example.com", ttl_seconds=3600,
        max_bytes=21_474_836_480, max_pending=2,
    )
    deps = make_deps(ingest_dir="/ingest", ingest_upload=cfg)
    for i in range(2):
        ledger.issue(
            deps.engine, channel_alias="alpha", filename=f"v{i}.mp4",
            size_bytes=10, video_sha256=_SHA, ttl_seconds=3600,
        )

    result = run_request_ingest_upload(
        deps=deps, channel="alpha", filename="v2.mp4", size_bytes=10,
        sha256=_SHA, actor=("http_token", "tok"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.PRECONDITION_FAILED
    assert result.error.details["max_pending"] == 2
    # No row was added — still exactly the two pre-existing pending uploads.
    assert ledger.count_pending_unexpired(deps.engine, now_unix=clock.now_unix()) == 2


def test_unconfigured_deployment_maps_to_precondition_failed(make_deps, spy_audit) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(ingest_dir="/ingest", ingest_upload=None)
    result = run_request_ingest_upload(
        deps=deps, channel="alpha", filename="v.mp4", size_bytes=10,
        sha256=_SHA, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.PRECONDITION_FAILED
