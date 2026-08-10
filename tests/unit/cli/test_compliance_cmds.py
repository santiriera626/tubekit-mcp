from __future__ import annotations

import json
from pathlib import Path

import yaml
from typer.testing import CliRunner

from tubekit.cli.__main__ import app

runner = CliRunner()
FIXTURES = Path("tests/unit/compliance/fixtures")


def test_compliance_list_prints_all_rules() -> None:
    result = runner.invoke(app, ["compliance", "list"])
    assert result.exit_code == 0
    for rid in (
        "AI_DISCLOSURE_MISSING",
        "TITLE_EMPTY",
        "TITLE_TOO_LONG",
        "DESCRIPTION_TOO_LONG",
        "TAGS_TOO_MANY_CHARS",
        "KIDS_FLAG_NOT_SET",
        "CLICKBAIT_PATTERN",
        "THUMBNAIL_MISSING",
    ):
        assert rid in result.stdout


def test_compliance_manifest_json() -> None:
    result = runner.invoke(app, ["compliance", "manifest", "--format", "json"])
    assert result.exit_code == 0
    parsed = json.loads(result.stdout)
    assert parsed["rule_count"] >= 8


def test_compliance_manifest_yaml() -> None:
    result = runner.invoke(app, ["compliance", "manifest", "--format", "yaml"])
    assert result.exit_code == 0
    parsed = yaml.safe_load(result.stdout)
    assert parsed["rule_count"] >= 8


def test_compliance_manifest_rejects_unknown_format() -> None:
    result = runner.invoke(app, ["compliance", "manifest", "--format", "toml"])
    assert result.exit_code == 2


def test_compliance_test_clean_fixture_exits_zero() -> None:
    result = runner.invoke(app, ["compliance", "test", str(FIXTURES / "clean.json")])
    assert result.exit_code == 0
    assert "passed" in result.stdout.lower()


def test_compliance_test_failing_fixture_exits_one() -> None:
    result = runner.invoke(
        app, ["compliance", "test", str(FIXTURES / "empty_title.json")]
    )
    assert result.exit_code == 1
    assert "TITLE_EMPTY" in result.stdout


def test_compliance_test_missing_disclosure_is_advisory() -> None:
    # WARNING severity: the report lists the rule but the fixture still passes.
    result = runner.invoke(
        app, ["compliance", "test", str(FIXTURES / "missing_disclosure.json")]
    )
    assert result.exit_code == 0
    assert "AI_DISCLOSURE_MISSING" in result.stdout
