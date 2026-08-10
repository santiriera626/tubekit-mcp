from __future__ import annotations

import pytest

from tubekit.idempotency.errors import IdempotencyConflict
from tubekit.models.envelope import ErrorCode, ToolResultFailure
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services.errors import (
    ComplianceFailed,
    PreconditionFailed,
    ValidationError,
    to_tool_error,
)
from tubekit.upstream.errors import ApiNotEnabled, NotFound, OAuthExpiredError, UpstreamError


def test_maps_upstream_taxonomy() -> None:
    assert to_tool_error(
        OAuthExpiredError(operation="o", http_status=403, message="m")
    ).error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED


def test_maps_api_not_enabled_with_suggestion() -> None:
    # A 403 accessNotConfigured (API disabled in the GCP project) maps to a
    # distinct api_not_enabled code carrying the console link, NOT
    # oauth_channel_expired (audit: the misleading mapping sent the operator
    # re-consenting a grant that was already valid).
    exc = ApiNotEnabled(
        operation="youtubeAnalytics.reports.query",
        http_status=403,
        message="YouTube Analytics API is disabled",
        reason="accessNotConfigured",
        help_url="https://console.developers.google.com/apis/api/"
        "youtubeanalytics.googleapis.com/overview?project=1",
    )
    result = to_tool_error(exc)
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.API_NOT_ENABLED
    assert result.error.details["reason"] == "accessNotConfigured"
    assert result.error.details["help_url"].endswith("project=1")
    assert "console" in result.error.details["suggestion"].lower()
    assert to_tool_error(
        NotFound(operation="o", resource="r")
    ).error.code is ErrorCode.NOT_FOUND
    assert to_tool_error(
        UpstreamError(operation="o", http_status=500, message="m")
    ).error.code is ErrorCode.UPSTREAM_ERROR


def test_maps_channel_oauth_expired() -> None:
    exc = ChannelOAuthExpired(
        channel_alias="alpha", token_fp="abcd1234",
        last_refresh_attempt_at=1, upstream_error_message="invalid_grant",
    )
    assert to_tool_error(exc).error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED


def test_maps_quota_exceeded_with_payload() -> None:
    exc = QuotaExceeded(
        bucket_key="gcp-p#data", channels_sharing_bucket=["alpha"],
        units_required=1600, units_remaining=10, quota_per_day=10000,
        reset_at_unix=1, retry_after_seconds=5, suggestion="wait",
    )
    result = to_tool_error(exc)
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.QUOTA_EXCEEDED
    assert result.error.details["units_remaining"] == 10


def test_maps_idempotency_conflict() -> None:
    exc = IdempotencyConflict(
        channel_alias="alpha", idempotency_key="k",
        stored_video_sha256="a", submitted_video_sha256="b",
        stored_created_at_unix=1,
    )
    assert to_tool_error(exc).error.code is ErrorCode.IDEMPOTENCY_CONFLICT


def test_maps_compliance_failed_and_validation_error() -> None:
    from tubekit.models.compliance import ComplianceReport

    report = ComplianceReport(passed=False, rule_count=7, violations=[], metadata_sha256="0" * 64)
    assert to_tool_error(ComplianceFailed(report=report)).error.code is ErrorCode.COMPLIANCE_VIOLATION
    assert to_tool_error(ValidationError("bad", details={"x": 1})).error.code is ErrorCode.VALIDATION_ERROR


def test_maps_invalid_idempotency_key() -> None:
    # A malformed idempotency_key (a ValueError subclass) must map to VALIDATION_ERROR,
    # not escape unmapped as a JSON-RPC -32603 internal error (audit finding #6).
    from tubekit.idempotency.ledger import InvalidIdempotencyKey

    result = to_tool_error(InvalidIdempotencyKey("idempotency_key must match [A-Za-z0-9_-]"))
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR
    assert "idempotency_key" in result.error.message


def test_maps_precondition_failed_through_single_mapping_point() -> None:
    # PRECONDITION_FAILED must flow through to_tool_error like every other domain
    # error (ADR D8 single-mapping-point), not be built inline at the call site
    # (audit finding #16). The marker carries message + structured details.
    result = to_tool_error(
        PreconditionFailed(
            "ingest brokering not configured",
            details={"pending": 32, "max_pending": 32},
        )
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.PRECONDITION_FAILED
    assert result.error.message == "ingest brokering not configured"
    assert result.error.details["pending"] == 32
    assert result.error.details["max_pending"] == 32


def test_unmapped_exception_is_reraised() -> None:
    with pytest.raises(RuntimeError):
        to_tool_error(RuntimeError("boom"))
