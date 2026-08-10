"""Compliance rule registry — rules-as-code (ADR D4).

Rules are pure functions ``VideoMetadata -> Violation | None`` registered at
import time via the ``@rule`` decorator. The registry is populated as a side
effect of importing ``tubekit.compliance.builtin`` and is read-only after boot
(``all_rules`` / ``get_rule`` return copies; there is no public mutation API).
No FastMCP imports live here — this module is service-tier (ADR D10).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass

from tubekit.models.compliance import ComplianceReport, Severity, Violation
from tubekit.models.video import VideoMetadata

RuleFunc = Callable[[VideoMetadata], Violation | None]


@dataclass(frozen=True)
class RuleSpec:
    """Static metadata + the pure predicate for one compliance rule."""

    id: str
    severity: Severity
    field: str
    description: str
    func: RuleFunc


_REGISTRY: dict[str, RuleSpec] = {}


def rule(
    *, id: str, severity: Severity, field: str
) -> Callable[[RuleFunc], RuleFunc]:
    """Register a pure compliance predicate under ``id``.

    The decorated function's docstring (first line) becomes the rule's
    human-facing ``description`` in the manifest. Raises ``ValueError`` on a
    duplicate id so two plug-ins cannot silently shadow each other.
    """

    def _decorate(func: RuleFunc) -> RuleFunc:
        if id in _REGISTRY:
            raise ValueError(f"compliance rule {id!r} is already registered")
        doc = (func.__doc__ or "").strip().splitlines()
        description = doc[0].strip() if doc else id
        _REGISTRY[id] = RuleSpec(
            id=id,
            severity=severity,
            field=field,
            description=description,
            func=func,
        )
        return func

    return _decorate


def get_rule(rule_id: str) -> RuleSpec:
    """Return the ``RuleSpec`` for ``rule_id`` or raise ``KeyError``."""
    return _REGISTRY[rule_id]


def all_rules() -> list[RuleSpec]:
    """Return a fresh list of every registered rule, sorted by id.

    The returned list is a copy; mutating it never affects the registry.
    """
    return sorted(_REGISTRY.values(), key=lambda r: r.id)


def rule_count() -> int:
    """Number of registered rules (ADR D4 ComplianceReport.rule_count source).

    Public so Plan 04 (services) and Plan 05 (server) can read the registry size
    without importing the private ``_REGISTRY`` dict. Defined as
    ``len(all_rules())`` (Plan 00 Seam 8).
    """
    return len(all_rules())


def evaluate(meta: VideoMetadata, *, thumbnail_present: bool) -> ComplianceReport:
    """Run every registered rule against ``meta`` and build a ComplianceReport.

    ``passed`` is true unless at least one ERROR-severity violation is found
    (ADR D4). ``rule_count`` is the number of rules evaluated. ``metadata_sha256``
    is the canonical-JSON sha256 of ``meta`` for audit correlation (matches the
    audit-log canonicalization in ADR D3).
    """
    from tubekit.compliance import builtin

    token = builtin.set_thumbnail_context(thumbnail_present)
    try:
        violations: list[Violation] = []
        rules = all_rules()
        for spec in rules:
            result = spec.func(meta)
            if result is not None:
                violations.append(result)
    finally:
        builtin.reset_thumbnail_context(token)

    canonical = json.dumps(
        meta.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    metadata_sha256 = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    passed = not any(v.severity is Severity.ERROR for v in violations)
    return ComplianceReport(
        passed=passed,
        violations=violations,
        rule_count=len(rules),
        metadata_sha256=metadata_sha256,
    )
