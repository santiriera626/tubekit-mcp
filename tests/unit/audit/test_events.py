from __future__ import annotations

import pytest

from tubekit.audit.events import (
    EventType,
    auth_token_used,
    compliance_validation_run,
    idempotency_conflict_detected,
    ingest_upload_completed,
    ingest_upload_failed,
    ingest_upload_requested,
    oauth_token_expired_detected,
    oauth_token_granted,
    oauth_token_refreshed,
    oauth_token_revoked,
    rate_limit_quota_exceeded,
    segment_sealed,
    video_metadata_updated,
    video_thumbnail_set,
    video_uploaded,
)


def test_event_type_slugs_match_adr() -> None:
    assert EventType.VIDEO_UPLOADED == "video.uploaded"
    assert EventType.VIDEO_THUMBNAIL_SET == "video.thumbnail_set"
    assert EventType.VIDEO_METADATA_UPDATED == "video.metadata_updated"
    assert EventType.OAUTH_TOKEN_GRANTED == "oauth.token_granted"
    assert EventType.OAUTH_TOKEN_REFRESHED == "oauth.token_refreshed"
    assert EventType.OAUTH_TOKEN_REVOKED == "oauth.token_revoked"
    assert EventType.COMPLIANCE_VALIDATION_RUN == "compliance.validation_run"
    assert EventType.RATE_LIMIT_QUOTA_EXCEEDED == "rate_limit.quota_exceeded"
    assert EventType.OAUTH_TOKEN_EXPIRED_DETECTED == "oauth.token_expired_detected"
    assert EventType.IDEMPOTENCY_CONFLICT_DETECTED == "idempotency.conflict_detected"
    assert EventType.AUTH_TOKEN_USED == "auth.token_used"
    assert EventType.SEGMENT_SEALED == "audit.segment_sealed"
    assert EventType.INGEST_UPLOAD_REQUESTED == "ingest.upload_requested"
    assert EventType.INGEST_UPLOAD_COMPLETED == "ingest.upload_completed"
    assert EventType.INGEST_UPLOAD_FAILED == "ingest.upload_failed"


def test_ingest_upload_event_payloads_carry_token_id_not_token() -> None:
    et, payload = ingest_upload_requested(
        token_id="ingu_ab12cd34ef56ab78",
        filename="demo_video.mp4",
        size_bytes=5_400_000_000,
        video_sha256="a" * 64,
        expires_at_unix=1_770_003_600,
    )
    assert et is EventType.INGEST_UPLOAD_REQUESTED
    assert payload == {
        "token_id": "ingu_ab12cd34ef56ab78",
        "filename": "demo_video.mp4",
        "size_bytes": 5_400_000_000,
        "video_sha256": "a" * 64,
        "expires_at_unix": 1_770_003_600,
    }

    et, payload = ingest_upload_completed(
        token_id="ingu_ab12cd34ef56ab78",
        filename="demo_video.mp4",
        size_bytes=5_400_000_000,
        video_sha256="a" * 64,
    )
    assert et is EventType.INGEST_UPLOAD_COMPLETED
    assert payload["token_id"] == "ingu_ab12cd34ef56ab78"

    et, payload = ingest_upload_failed(
        token_id="ingu_ab12cd34ef56ab78",
        filename="demo_video.mp4",
        reason="sha256_mismatch",
    )
    assert et is EventType.INGEST_UPLOAD_FAILED
    assert payload == {
        "token_id": "ingu_ab12cd34ef56ab78",
        "filename": "demo_video.mp4",
        "reason": "sha256_mismatch",
    }


def test_video_uploaded_payload_shape() -> None:
    et, payload = video_uploaded(
        video_id="vid123",
        idempotency_key="mm-2026-05-29-track-04",
        ai_disclosure=True,
        video_sha256="a" * 64,
    )
    assert et is EventType.VIDEO_UPLOADED
    assert payload == {
        "video_id": "vid123",
        "idempotency_key": "mm-2026-05-29-track-04",
        "ai_disclosure": True,
        "video_sha256": "a" * 64,
    }


def test_oauth_token_refreshed_carries_fingerprints_only() -> None:
    et, payload = oauth_token_refreshed(old_token_fp="ab12cd34", new_token_fp="ef56ab78")
    assert et is EventType.OAUTH_TOKEN_REFRESHED
    assert payload == {"old_token_fp": "ab12cd34", "new_token_fp": "ef56ab78"}


def test_oauth_token_granted_payload() -> None:
    et, payload = oauth_token_granted(
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
        token_fp="ab12cd34",
        flow="device_code",
    )
    assert et is EventType.OAUTH_TOKEN_GRANTED
    assert payload["token_fp"] == "ab12cd34"
    assert payload["flow"] == "device_code"
    assert payload["scopes"] == ["https://www.googleapis.com/auth/youtube.upload"]


def test_compliance_validation_run_payload() -> None:
    et, payload = compliance_validation_run(
        input_sha256="b" * 64,
        passed=False,
        violations=[{"rule_id": "TITLE_TOO_LONG", "severity": "error"}],
    )
    assert et is EventType.COMPLIANCE_VALIDATION_RUN
    assert payload["passed"] is False
    assert payload["violations"] == [{"rule_id": "TITLE_TOO_LONG", "severity": "error"}]


def test_rate_limit_quota_exceeded_payload() -> None:
    et, payload = rate_limit_quota_exceeded(
        bucket_key="gcp-demo-project-prod#data",
        tool="upload_video",
        units_required=1600,
        units_remaining=320,
        quota_per_day=10000,
    )
    assert et is EventType.RATE_LIMIT_QUOTA_EXCEEDED
    assert payload["bucket_key"] == "gcp-demo-project-prod#data"
    assert payload["units_required"] == 1600


def test_idempotency_conflict_payload() -> None:
    et, payload = idempotency_conflict_detected(
        idempotency_key="mm-track-04",
        stored_video_sha256="a" * 64,
        submitted_video_sha256="b" * 64,
    )
    assert et is EventType.IDEMPOTENCY_CONFLICT_DETECTED
    assert payload["stored_video_sha256"] == "a" * 64
    assert payload["submitted_video_sha256"] == "b" * 64


def test_auth_token_used_truncates_ip_to_slash24() -> None:
    et, payload = auth_token_used(tool="upload_video", client_ip="203.0.113.47", outcome="ok")
    assert et is EventType.AUTH_TOKEN_USED
    assert payload["client_ip_prefix"] == "203.0.113.0/24"
    assert payload["outcome"] == "ok"
    assert "client_ip" not in payload  # full IP must never be stored (D3/D9 PII)


def test_auth_token_used_handles_ipv6() -> None:
    _, payload = auth_token_used(tool="get_analytics", client_ip="2001:db8::dead:beef", outcome="ok")
    assert payload["client_ip_prefix"].endswith("/24")


def test_segment_sealed_payload() -> None:
    et, payload = segment_sealed(
        segment_index=3,
        from_seq=100001,
        to_seq=150000,
        row_count=49999,
        segment_master_hash="c" * 64,
        export_path="audit_seg_3.jsonl.zst",
    )
    assert et is EventType.SEGMENT_SEALED
    assert payload["segment_index"] == 3
    assert payload["segment_master_hash"] == "c" * 64
    assert payload["row_count"] == 49999


def test_thumbnail_and_metadata_and_revoke_and_expired() -> None:
    _, t = video_thumbnail_set(video_id="v1", thumbnail_sha256="d" * 64)
    assert t == {"video_id": "v1", "thumbnail_sha256": "d" * 64}

    _, m = video_metadata_updated(
        video_id="v1",
        fields_changed={"title": {"before": "old", "after": "new"}},
    )
    assert m["fields_changed"]["title"]["after"] == "new"

    _, r = oauth_token_revoked(reason="manual rotation")
    assert r == {"reason": "manual rotation"}

    _, e = oauth_token_expired_detected(
        token_fp="ab12cd34",
        last_refresh_attempt_at=1748448000,
        upstream_error_message="invalid_grant",
    )
    assert e["token_fp"] == "ab12cd34"
    assert e["upstream_error_message"] == "invalid_grant"


@pytest.mark.parametrize("bad_ip", ["", "not-an-ip", "999.999.999.999"])
def test_auth_token_used_rejects_bad_ip(bad_ip: str) -> None:
    with pytest.raises(ValueError):
        auth_token_used(tool="x", client_ip=bad_ip, outcome="ok")
