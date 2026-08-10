from __future__ import annotations

import pytest

from tubekit.idempotency.errors import IdempotencyConflict
from tubekit.models.compliance import Action, ComplianceReport, Severity, Suggestion, Violation
from tubekit.models.envelope import ErrorCode, ToolResultFailure
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.tools._envelope import ComplianceFailed, ValidationError, to_failure
from tubekit.upstream.errors import NotFound, UpstreamError


def test_quota_exceeded_maps_to_quota_exceeded_code() -> None:
    err = QuotaExceeded(
        bucket_key="gcp-x#data",
        channels_sharing_bucket=["alpha", "beta"],
        units_required=1600,
        units_remaining=320,
        quota_per_day=10000,
        reset_at_unix=1748505600,
        retry_after_seconds=18420,
        suggestion="Try channel='beta' or wait 5h7m.",
    )
    failure = to_failure(err)
    assert isinstance(failure, ToolResultFailure)
    assert failure.error.code == ErrorCode.QUOTA_EXCEEDED
    assert failure.error.details["bucket_key"] == "gcp-x#data"
    assert failure.error.details["units_required"] == 1600
    assert failure.error.details["channels_sharing_bucket"] == ["alpha", "beta"]


def test_idempotency_conflict_maps_with_both_hashes() -> None:
    err = IdempotencyConflict(
        channel_alias="alpha",
        idempotency_key="batch-04",
        stored_video_sha256="ab12",
        submitted_video_sha256="cd34",
        stored_created_at_unix=1748460000,
    )
    failure = to_failure(err)
    assert failure.error.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert failure.error.details["stored_video_sha256"] == "ab12"
    assert failure.error.details["submitted_video_sha256"] == "cd34"


def test_oauth_channel_expired_maps() -> None:
    err = ChannelOAuthExpired(
        channel_alias="alpha",
        token_fp="ab12cd34",
        last_refresh_attempt_at=1748460000,
        upstream_error_message="invalid_grant",
    )
    failure = to_failure(err)
    assert failure.error.code == ErrorCode.OAUTH_CHANNEL_EXPIRED
    assert failure.error.details["token_fp"] == "ab12cd34"


def test_upstream_error_maps_and_carries_http_status() -> None:
    failure = to_failure(
        UpstreamError(operation="youtube.videos.insert", http_status=503, message="backend")
    )
    assert failure.error.code == ErrorCode.UPSTREAM_ERROR
    assert failure.error.details["http_status"] == 503


def test_not_found_maps() -> None:
    failure = to_failure(NotFound(resource="video:abc"))
    assert failure.error.code == ErrorCode.NOT_FOUND


def test_validation_error_maps() -> None:
    failure = to_failure(ValidationError(message="bad page_size", details={"field": "page_size"}))
    assert failure.error.code == ErrorCode.VALIDATION_ERROR
    assert failure.error.details["field"] == "page_size"


def test_compliance_failed_carries_report_and_suggestions() -> None:
    report = ComplianceReport(
        passed=False,
        violations=[
            Violation(
                rule_id="AI_DISCLOSURE_MISSING",
                severity=Severity.ERROR,
                field_path="metadata.ai_disclosure",
                human_message="AI disclosure flag must be set.",
                suggestion=Suggestion(action=Action.SET, field="metadata.ai_disclosure", value=True),
            )
        ],
        rule_count=7,
        metadata_sha256="a" * 64,
    )
    failure = to_failure(ComplianceFailed(report=report))
    assert failure.error.code == ErrorCode.COMPLIANCE_VIOLATION
    violations = failure.error.details["violations"]
    assert violations[0]["rule_id"] == "AI_DISCLOSURE_MISSING"
    assert violations[0]["suggestion"]["action"] == "set"
    assert violations[0]["suggestion"]["value"] is True


def test_unknown_exception_reraises() -> None:
    with pytest.raises(RuntimeError):
        to_failure(RuntimeError("not a domain error"))
