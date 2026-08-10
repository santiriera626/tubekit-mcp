from __future__ import annotations

import pytest

from tubekit.compliance import builtin
from tubekit.models.compliance import Action, Severity
from tubekit.models.video import VideoMetadata


def _meta(**overrides: object) -> VideoMetadata:
    base: dict[str, object] = {
        "title": "A quiet instrumental mix",
        "description": "Background instrumental track.",
        "tags": ["alpha"],
        "ai_disclosure": True,
        "made_for_kids": False,
        "category_id": "10",
    }
    base.update(overrides)
    return VideoMetadata(**base)  # type: ignore[arg-type]


def test_ai_disclosure_missing_is_warning_with_set_suggestion() -> None:
    # Advisory since 2026-07-12: the disclosure decision belongs to the channel
    # owner (the human toggle), so the rule reports but must never block.
    v = builtin.check_ai_disclosure(_meta(ai_disclosure=False))
    assert v is not None
    assert v.rule_id == "AI_DISCLOSURE_MISSING"
    assert v.severity is Severity.WARNING
    assert v.suggestion is not None
    assert v.suggestion.action is Action.SET
    assert v.suggestion.field == "metadata.ai_disclosure"
    assert v.suggestion.value is True


def test_ai_disclosure_present_is_clean() -> None:
    assert builtin.check_ai_disclosure(_meta(ai_disclosure=True)) is None


def test_title_empty_detects_whitespace_only() -> None:
    v = builtin.check_title_empty(_meta(title="   "))
    assert v is not None and v.severity is Severity.ERROR
    assert builtin.check_title_empty(_meta(title="real")) is None


def test_title_too_long_boundary() -> None:
    assert builtin.check_title_too_long(_meta(title="x" * 100)) is None
    v = builtin.check_title_too_long(_meta(title="x" * 101))
    assert v is not None
    assert v.suggestion is not None
    assert v.suggestion.action is Action.TRUNCATE
    assert v.suggestion.value == 100


def test_description_too_long_boundary() -> None:
    assert builtin.check_description_too_long(_meta(description="x" * 5000)) is None
    v = builtin.check_description_too_long(_meta(description="x" * 5001))
    assert v is not None
    assert v.suggestion is not None
    assert v.suggestion.action is Action.TRUNCATE
    assert v.suggestion.value == 5000


def test_tags_too_many_chars_boundary() -> None:
    assert builtin.check_tags_too_many_chars(_meta(tags=["a" * 500])) is None
    v = builtin.check_tags_too_many_chars(_meta(tags=["a" * 501]))
    assert v is not None and v.severity is Severity.ERROR


def test_kids_flag_not_set_warns_only_when_none() -> None:
    assert builtin.check_kids_flag_not_set(_meta(made_for_kids=False)) is None
    assert builtin.check_kids_flag_not_set(_meta(made_for_kids=True)) is None
    v = builtin.check_kids_flag_not_set(_meta(made_for_kids=None))
    assert v is not None and v.severity is Severity.WARNING


@pytest.mark.parametrize(
    "title",
    [
        "YOU WON'T BELIEVE what happened",
        "My garden GONE WRONG",
        "DOCTORS HATE this one trick",
        "I was SHOCKED by the result",
        "FINALLY THE TRUTH about alpha",
        "you won't believe this",  # case-insensitive
    ],
)
def test_clickbait_pattern_matches_documented_regexes(title: str) -> None:
    v = builtin.check_clickbait_pattern(_meta(title=title))
    assert v is not None
    assert v.rule_id == "CLICKBAIT_PATTERN"
    assert v.severity is Severity.WARNING


def test_clickbait_pattern_clean_title() -> None:
    assert builtin.check_clickbait_pattern(_meta(title="A quiet instrumental mix")) is None


def test_thumbnail_missing_uses_explicit_flag() -> None:
    assert builtin.check_thumbnail_missing(_meta(), thumbnail_present=True) is None
    v = builtin.check_thumbnail_missing(_meta(), thumbnail_present=False)
    assert v is not None and v.severity is Severity.WARNING


def test_all_eight_rules_registered() -> None:
    from tubekit.compliance import registry as reg

    ids = {r.id for r in reg.all_rules()}
    assert {
        "AI_DISCLOSURE_MISSING",
        "TITLE_EMPTY",
        "TITLE_TOO_LONG",
        "DESCRIPTION_TOO_LONG",
        "TAGS_TOO_MANY_CHARS",
        "KIDS_FLAG_NOT_SET",
        "CLICKBAIT_PATTERN",
        "THUMBNAIL_MISSING",
    } <= ids
