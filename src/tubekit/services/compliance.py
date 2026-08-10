"""run_validation service (ADR §3.1, D4, D10). Pure Python — no FastMCP."""

from __future__ import annotations

import hashlib
import json

from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.models.envelope import ToolResult, ToolResultSuccess
from tubekit.models.video import VideoMetadata
from tubekit.services._common import resolve_channel
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error


def _metadata_sha256(metadata: VideoMetadata) -> str:
    canonical = json.dumps(metadata.model_dump(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_validation(
    *,
    deps: ServiceDeps,
    channel: str,
    metadata: VideoMetadata,
    thumbnail_present: bool,
    actor: tuple[str, str],
) -> ToolResult:
    """Run the rule registry; return the ComplianceReport as success data.

    A failing report (``passed=false``) is NOT a tool failure — it is data the
    LLM reads and self-corrects against (ADR D8).
    """
    try:
        cfg = resolve_channel(deps, channel)
    except ValidationError as exc:
        return to_tool_error(exc)

    report = deps.compliance_registry.evaluate(metadata, thumbnail_present=thumbnail_present)
    input_sha256 = _metadata_sha256(metadata)
    actor_type, actor_id = actor
    append_event(
        deps.engine,
        event_type=EventType.COMPLIANCE_VALIDATION_RUN,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={
            "input_sha256": input_sha256,
            "passed": report.passed,
            "violations": [
                {"rule_id": v.rule_id, "severity": v.severity.value} for v in report.violations
            ],
        },
    )
    return ToolResultSuccess(data=report.model_dump(mode="json"))
