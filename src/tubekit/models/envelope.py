"""Tool result envelope and error model (ADR D8)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ErrorCode(StrEnum):
    VALIDATION_ERROR = "validation_error"
    COMPLIANCE_VIOLATION = "compliance_violation"
    QUOTA_EXCEEDED = "quota_exceeded"
    OAUTH_CHANNEL_EXPIRED = "oauth_channel_expired"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    UPSTREAM_ERROR = "upstream_error"
    NOT_FOUND = "not_found"
    PRECONDITION_FAILED = "precondition_failed"
    API_NOT_ENABLED = "api_not_enabled"


class ToolError(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: ErrorCode
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ToolResultSuccess(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[True] = True
    data: dict[str, Any]
    quota_warning: dict[str, Any] | None = None


class ToolResultFailure(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: Literal[False] = False
    error: ToolError


ToolResult = ToolResultSuccess | ToolResultFailure
"""Discriminated union on the `ok` field."""
