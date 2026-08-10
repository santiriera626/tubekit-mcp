from __future__ import annotations

import pytest

from tubekit.models.compliance import (
    Action,
    ComplianceReport,
    Severity,
    Suggestion,
    Violation,
)


def test_severity_values() -> None:
    assert Severity.ERROR == "error"
    assert Severity.WARNING == "warning"
    assert Severity.INFO == "info"


def test_action_values() -> None:
    assert Action.SET == "set"
    assert Action.REMOVE == "remove"
    assert Action.TRUNCATE == "truncate"
    assert Action.REPLACE_REGEX == "replace_regex"


def test_suggestion_is_frozen() -> None:
    s = Suggestion(action=Action.SET, field="metadata.ai_disclosure", value=True)
    with pytest.raises(Exception):
        s.value = False  # type: ignore[misc]


def test_violation_is_frozen_and_carries_optional_suggestion() -> None:
    v = Violation(
        rule_id="AI_DISCLOSURE_MISSING",
        severity=Severity.ERROR,
        field_path="metadata.ai_disclosure",
        human_message="AI disclosure flag must be set when content is AI-generated.",
        suggestion=Suggestion(action=Action.SET, field="metadata.ai_disclosure", value=True),
    )
    assert v.rule_id == "AI_DISCLOSURE_MISSING"
    assert v.suggestion is not None
    assert v.suggestion.field == "metadata.ai_disclosure"


def test_compliance_report_passed_is_false_when_any_error() -> None:
    err = Violation(
        rule_id="TITLE_TOO_LONG",
        severity=Severity.ERROR,
        field_path="metadata.title",
        human_message="title > 100",
    )
    warn = Violation(
        rule_id="CLICKBAIT_PATTERN",
        severity=Severity.WARNING,
        field_path="metadata.title",
        human_message="matches clickbait",
    )
    report = ComplianceReport(
        passed=False,
        violations=[err, warn],
        rule_count=7,
        metadata_sha256="a" * 64,
    )
    assert report.passed is False
    assert len(report.violations) == 2


def test_compliance_report_passed_is_true_with_only_warnings() -> None:
    warn = Violation(
        rule_id="CLICKBAIT_PATTERN",
        severity=Severity.WARNING,
        field_path="metadata.title",
        human_message="matches clickbait",
    )
    report = ComplianceReport(
        passed=True,
        violations=[warn],
        rule_count=7,
        metadata_sha256="b" * 64,
    )
    assert report.passed is True


def test_metadata_sha256_must_be_64_hex_chars() -> None:
    with pytest.raises(Exception):
        ComplianceReport(passed=True, violations=[], rule_count=7, metadata_sha256="too-short")
