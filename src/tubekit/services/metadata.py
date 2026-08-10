"""run_update_metadata service (ADR §3.4, D4 post-patch compliance, D5, D8)."""

from __future__ import annotations

from typing import Any

from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.models.envelope import ToolResult
from tubekit.models.video import VideoMetadata, VideoMetadataPatch
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    resolve_channel,
    success_with_quota,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ComplianceFailed, ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_TOOL = "update_metadata"


def _merge_for_compliance(
    current_snippet: dict[str, Any], patch: VideoMetadataPatch
) -> VideoMetadata:
    """Build the post-patch VideoMetadata for the compliance re-check (D4)."""
    return VideoMetadata(
        title=patch.title if patch.title is not None else current_snippet.get("title", ""),
        description=(
            patch.description
            if patch.description is not None
            else current_snippet.get("description", "")
        ),
        tags=patch.tags if patch.tags is not None else current_snippet.get("tags", []),
        ai_disclosure=patch.ai_disclosure if patch.ai_disclosure is not None else True,
        made_for_kids=patch.made_for_kids,
        category_id=(
            patch.category_id
            if patch.category_id is not None
            else current_snippet.get("categoryId", "10")
        ),
    )


def run_update_metadata(
    *,
    deps: ServiceDeps,
    channel: str,
    video_id: str,
    patch: VideoMetadataPatch,
    actor: tuple[str, str],
) -> ToolResult:
    engine = deps.engine
    actor_type, actor_id = actor
    # Canonical precondition order (audit #3): resolve -> OAuth, before any quota.
    try:
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
    except (ValidationError, ChannelOAuthExpired) as exc:
        return to_tool_error(exc)

    # Read current state to compute diff and run post-patch compliance.
    try:
        current = deps.youtube_for(cfg.alias).get_video_snippet(video_id=video_id)
    except UpstreamError as exc:
        return to_tool_error(exc)
    current_snippet: dict[str, Any] = current["snippet"]

    post_patch = _merge_for_compliance(current_snippet, patch)
    report = deps.compliance_registry.evaluate(post_patch, thumbnail_present=True)
    if not report.passed:
        return to_tool_error(ComplianceFailed(report=report))

    # Quota after compliance (no point charging a doomed call).
    try:
        outcome = charge_quota(deps, cfg, tool=_TOOL)
    except QuotaExceeded as exc:
        return to_tool_error(exc)

    # videos.update REPLACES each part it is given, so a partial patch must resend
    # the *full* merged sub-object or YouTube blanks the fields we omit. We only
    # touch a part when the patch actually changes one of its fields.
    snippet_patch: dict[str, Any] = {}
    snippet_fields = (
        patch.title,
        patch.description,
        patch.tags,
        patch.category_id,
        patch.default_language,
        patch.default_audio_language,
    )
    if any(v is not None for v in snippet_fields):
        snippet_patch = {
            "title": post_patch.title,
            "description": post_patch.description,
            "tags": post_patch.tags,
            "categoryId": post_patch.category_id,
        }
        for key, patched in (
            ("defaultLanguage", patch.default_language),
            ("defaultAudioLanguage", patch.default_audio_language),
        ):
            merged = patched if patched is not None else current_snippet.get(key)
            if merged is not None:
                snippet_patch[key] = merged

    current_status: dict[str, Any] = current["status"]
    status_patch: dict[str, Any] = {}
    status_fields = (
        patch.privacy_status,
        patch.made_for_kids,
        patch.ai_disclosure,
        patch.embeddable,
        patch.license,
    )
    if any(v is not None for v in status_fields):
        status_merge: list[tuple[str, Any]] = [
            ("privacyStatus", patch.privacy_status),
            ("selfDeclaredMadeForKids", patch.made_for_kids),
            ("containsSyntheticMedia", patch.ai_disclosure),
            ("embeddable", patch.embeddable),
            ("license", patch.license),
        ]
        for key, patched in status_merge:
            merged = patched if patched is not None else current_status.get(key)
            if merged is not None:
                status_patch[key] = merged

    try:
        deps.youtube_for(cfg.alias).update_video(
            video_id=video_id, snippet=snippet_patch, status=status_patch
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    fields_changed: dict[str, dict[str, Any]] = {}
    for field, after in snippet_patch.items():
        before = current_snippet.get(field)
        if before != after:
            fields_changed[field] = {"before": before, "after": after}
    for field, after in status_patch.items():
        before = current["status"].get(field)
        if before != after:
            fields_changed[field] = {"before": before, "after": after}

    append_event(
        engine,
        event_type=EventType.VIDEO_METADATA_UPDATED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={"video_id": video_id, "fields_changed": fields_changed},
    )
    data: dict[str, Any] = {"fields_changed": fields_changed}
    return success_with_quota(data, outcome)
