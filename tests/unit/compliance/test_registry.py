from __future__ import annotations

import pytest

from tubekit.models.compliance import Severity, Violation
from tubekit.models.video import VideoMetadata


def _meta(**overrides: object) -> VideoMetadata:
    base: dict[str, object] = {
        "title": "ok",
        "description": "ok",
        "tags": [],
        "ai_disclosure": True,
        "made_for_kids": False,
        "category_id": "10",
    }
    base.update(overrides)
    return VideoMetadata(**base)  # type: ignore[arg-type]


def test_rule_decorator_registers_metadata() -> None:
    from tubekit.compliance import registry as reg

    @reg.rule(id="TEST_RULE", severity=Severity.WARNING, field="metadata.title")
    def _check(meta: VideoMetadata) -> Violation | None:
        return None

    spec = reg.get_rule("TEST_RULE")
    assert spec.id == "TEST_RULE"
    assert spec.severity is Severity.WARNING
    assert spec.field == "metadata.title"
    assert spec.func is _check
    # cleanup so the global registry is not polluted across tests
    reg._REGISTRY.pop("TEST_RULE")


def test_duplicate_rule_id_is_rejected() -> None:
    from tubekit.compliance import registry as reg

    @reg.rule(id="DUP_RULE", severity=Severity.ERROR, field="metadata.title")
    def _a(meta: VideoMetadata) -> Violation | None:
        return None

    with pytest.raises(ValueError, match="already registered"):

        @reg.rule(id="DUP_RULE", severity=Severity.ERROR, field="metadata.title")
        def _b(meta: VideoMetadata) -> Violation | None:
            return None

    reg._REGISTRY.pop("DUP_RULE")


def test_all_rules_returns_a_copy_sorted_by_id() -> None:
    from tubekit.compliance import builtin  # noqa: F401  (populates registry)
    from tubekit.compliance import registry as reg

    rules = reg.all_rules()
    ids = [r.id for r in rules]
    assert ids == sorted(ids)
    # mutating the returned list must not affect the registry
    rules.clear()
    assert len(reg.all_rules()) >= 8


def test_get_unknown_rule_raises_keyerror() -> None:
    from tubekit.compliance import registry as reg

    with pytest.raises(KeyError):
        reg.get_rule("NOPE_NOT_A_RULE")


def test_rule_count_equals_all_rules_len() -> None:
    from tubekit.compliance import builtin  # noqa: F401  (populates registry)
    from tubekit.compliance import registry as reg

    assert reg.rule_count() == len(reg.all_rules())
    assert reg.rule_count() >= 8
