from __future__ import annotations

import hashlib
import json

from tubekit.compliance import builtin  # noqa: F401  (populate registry)
from tubekit.compliance.registry import all_rules, evaluate
from tubekit.models.compliance import Severity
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


def test_clean_metadata_passes() -> None:
    report = evaluate(_meta(), thumbnail_present=True)
    assert report.passed is True
    assert report.violations == []
    assert report.rule_count == len(all_rules())


def test_missing_disclosure_warns_but_passes() -> None:
    report = evaluate(_meta(ai_disclosure=False), thumbnail_present=True)
    assert report.passed is True
    v = next(v for v in report.violations if v.rule_id == "AI_DISCLOSURE_MISSING")
    assert v.severity is Severity.WARNING


def test_only_warnings_still_passes() -> None:
    report = evaluate(_meta(made_for_kids=None), thumbnail_present=False)
    rule_ids = {v.rule_id for v in report.violations}
    assert "KIDS_FLAG_NOT_SET" in rule_ids
    assert "THUMBNAIL_MISSING" in rule_ids
    assert all(v.severity is Severity.WARNING for v in report.violations)
    assert report.passed is True


def test_metadata_sha256_is_canonical_json_digest() -> None:
    meta = _meta()
    report = evaluate(meta, thumbnail_present=True)
    canonical = json.dumps(
        meta.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert report.metadata_sha256 == expected


def test_thumbnail_context_does_not_leak() -> None:
    evaluate(_meta(), thumbnail_present=False)
    # A subsequent evaluation with present=True must not see the prior False.
    report = evaluate(_meta(), thumbnail_present=True)
    assert all(v.rule_id != "THUMBNAIL_MISSING" for v in report.violations)
