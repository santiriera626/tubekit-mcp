"""Compliance catalog exporter (ADR D4).

Emits the rule registry as a YAML/JSON document for external auditors — the
"rules-as-data" affordance without a runtime predicate engine. Pure: it reads
the read-only registry and serialises, no FastMCP imports.
"""

from __future__ import annotations

import json
from typing import Any, Literal

import yaml

from tubekit.compliance.registry import all_rules

ManifestFormat = Literal["yaml", "json"]


def build_manifest() -> dict[str, Any]:
    """Build the manifest dict: ``{version, rule_count, rules: [...]}``."""
    rules = all_rules()
    return {
        "version": 1,
        "rule_count": len(rules),
        "rules": [
            {
                "id": spec.id,
                "severity": str(spec.severity),
                "field": spec.field,
                "description": spec.description,
            }
            for spec in rules
        ],
    }


def export_manifest(*, fmt: ManifestFormat) -> str:
    """Serialise the manifest as a YAML or JSON string."""
    manifest = build_manifest()
    if fmt == "json":
        return json.dumps(manifest, indent=2, sort_keys=True)
    if fmt == "yaml":
        return yaml.safe_dump(manifest, sort_keys=True, default_flow_style=False)
    raise ValueError(f"unsupported format {fmt!r}; expected 'yaml' or 'json'")
