from __future__ import annotations

import json

import pytest
import yaml

from tubekit.compliance import builtin  # noqa: F401  (populate registry)
from tubekit.compliance.manifest import build_manifest, export_manifest
from tubekit.compliance.registry import all_rules


def test_build_manifest_shape() -> None:
    manifest = build_manifest()
    assert manifest["rule_count"] == len(all_rules())
    assert isinstance(manifest["rules"], list)
    first = manifest["rules"][0]
    assert set(first) == {"id", "severity", "field", "description"}


def test_manifest_rules_sorted_by_id() -> None:
    manifest = build_manifest()
    ids = [r["id"] for r in manifest["rules"]]
    assert ids == sorted(ids)


def test_export_json_round_trips() -> None:
    text = export_manifest(fmt="json")
    parsed = json.loads(text)
    assert parsed["rule_count"] == len(all_rules())


def test_export_yaml_round_trips() -> None:
    text = export_manifest(fmt="yaml")
    parsed = yaml.safe_load(text)
    assert parsed["rule_count"] == len(all_rules())
    assert {"id", "severity", "field", "description"} == set(parsed["rules"][0])


def test_export_rejects_unknown_format() -> None:
    with pytest.raises(ValueError, match="unsupported format"):
        export_manifest(fmt="toml")  # type: ignore[arg-type]


def test_severity_serialised_as_string() -> None:
    manifest = build_manifest()
    assert all(isinstance(r["severity"], str) for r in manifest["rules"])
