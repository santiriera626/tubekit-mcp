from __future__ import annotations

import pytest

from tubekit.models.envelope import (
    ErrorCode,
    ToolError,
    ToolResult,
    ToolResultFailure,
    ToolResultSuccess,
)


def test_success_serialises_with_ok_true() -> None:
    result: ToolResult = ToolResultSuccess(data={"video_id": "abc"})
    dumped = result.model_dump()
    assert dumped == {"ok": True, "data": {"video_id": "abc"}, "quota_warning": None}


def test_failure_serialises_with_ok_false_and_error() -> None:
    result: ToolResult = ToolResultFailure(
        error=ToolError(
            code=ErrorCode.COMPLIANCE_VIOLATION,
            message="missing AI disclosure",
            details={"rule_id": "AI_DISCLOSURE_MISSING"},
        )
    )
    dumped = result.model_dump()
    assert dumped["ok"] is False
    assert dumped["error"]["code"] == "compliance_violation"
    assert dumped["error"]["details"] == {"rule_id": "AI_DISCLOSURE_MISSING"}


def test_discriminator_round_trip_from_dict() -> None:
    payload = {"ok": True, "data": {"x": 1}}
    parsed = ToolResultSuccess.model_validate(payload)
    assert parsed.ok is True
    assert parsed.data == {"x": 1}


def test_error_codes_are_stable_slugs() -> None:
    assert ErrorCode.VALIDATION_ERROR == "validation_error"
    assert ErrorCode.COMPLIANCE_VIOLATION == "compliance_violation"
    assert ErrorCode.QUOTA_EXCEEDED == "quota_exceeded"
    assert ErrorCode.OAUTH_CHANNEL_EXPIRED == "oauth_channel_expired"
    assert ErrorCode.IDEMPOTENCY_CONFLICT == "idempotency_conflict"
    assert ErrorCode.UPSTREAM_ERROR == "upstream_error"
    assert ErrorCode.NOT_FOUND == "not_found"
    assert ErrorCode.PRECONDITION_FAILED == "precondition_failed"


def test_failure_requires_error_payload() -> None:
    with pytest.raises(Exception):
        ToolResultFailure()  # type: ignore[call-arg]
