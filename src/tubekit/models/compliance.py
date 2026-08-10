"""Compliance models (ADR D4)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Action(StrEnum):
    SET = "set"
    REMOVE = "remove"
    TRUNCATE = "truncate"
    REPLACE_REGEX = "replace_regex"


class Suggestion(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: Action
    field: str
    value: Any | None = None
    pattern: str | None = None
    replacement: str | None = None


class Violation(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    severity: Severity
    field_path: str
    human_message: str
    suggestion: Suggestion | None = None


class ComplianceReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    violations: list[Violation] = Field(default_factory=list)
    rule_count: int
    metadata_sha256: str

    @field_validator("metadata_sha256")
    @classmethod
    def _hex64(cls, v: str) -> str:
        if len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("metadata_sha256 must be 64 lowercase hex chars")
        return v
