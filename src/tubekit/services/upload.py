"""run_upload service: the full compliance→idempotency→oauth→quota→upstream
→audit composition (ADR §3.2, D2/D3/D4/D5/D6/D8/D10). Pure Python — no FastMCP.

OAuth liveness gates ahead of the quota decrement so a dead grant fails without
burning the 1600-unit upload cost — the refresh fails before
videos.insert reaches the metered Data API.

Accepted quota over-count (audit #3, second half): the 1600-unit charge is
committed *before* videos.insert, so a transient upstream failure (5xx) after the
decrement leaves the local ledger having counted units Google never billed. We do
NOT compensate with a negative ledger entry: classifying "clearly transient" is
ambiguous, a refund races the daily reset, and the drift self-heals at the LA
midnight reset. The conservative over-count (throttle slightly early) is preferred
to an under-count (exceed Google's real quota). Formalized as the known
residual in ADR 0003 §3. ``test_upload_upstream_failure_keeps_quota_charged``
pins this behavior.

Related: ``videos.insert`` is never auto-retried at the client layer
(``call_with_retry(allow_retry=False)``): a transient failure can arrive after
YouTube already created the video, and a restarted upload would create a second
one. The failure surfaces to the caller, whose idempotency_key replays THIS
service's stored result only when the first attempt actually persisted one —
after a surfaced transient error, check the channel before re-calling.
"""

from __future__ import annotations

import json
from typing import Any

from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.idempotency.errors import IdempotencyConflict
from tubekit.idempotency.ledger import InvalidIdempotencyKey, lookup, validate_key
from tubekit.idempotency.ledger import store as store_idem
from tubekit.models.envelope import ToolResult, ToolResultSuccess
from tubekit.models.video import VideoMetadata
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    purge_ingest_source,
    resolve_channel,
    success_with_quota,
)
from tubekit.services._media import (
    ingest_suggestion,
    is_media_path_allowed,
    sha256_file,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ComplianceFailed, ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_TOOL = "upload_video"


def run_upload(
    *,
    deps: ServiceDeps,
    channel: str,
    video_path: str,
    metadata: VideoMetadata,
    idempotency_key: str,
    privacy_status: str = "private",
    notify_subscribers: bool = False,
    actor: tuple[str, str],
) -> ToolResult:
    engine = deps.engine
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
    except ValidationError as exc:  # UnknownChannel etc.
        return to_tool_error(exc)

    # 0. Validate the idempotency_key up front (D6 format) — BEFORE hashing the file.
    #    lookup() re-validates as defense in depth, but failing fast here avoids hashing
    #    a multi-GB video for a malformed key and yields VALIDATION_ERROR (audit #6).
    try:
        validate_key(idempotency_key)
    except InvalidIdempotencyKey as exc:
        return to_tool_error(exc)

    # 1. Compliance — abort if not passed (D4).
    report = deps.compliance_registry.evaluate(metadata, thumbnail_present=False)
    if not report.passed:
        return to_tool_error(ComplianceFailed(report=report))

    # 2. Idempotency lookup (D6). Hash matches -> replay; differs -> conflict
    #    (lookup raises IdempotencyConflict internally on mismatch).
    #    The hash is also where a client-local video_path surfaces: the server
    #    only sees its own disk, so map any read failure (ENOENT/EISDIR/EACCES)
    #    to validation_error with the ingest convention instead of leaking a
    #    raw OSError as a JSON-RPC internal error.
    #    Before that read happens, fence which paths an HTTP caller may have the
    #    server open at all (audit #2): the token's scope covers a channel and a
    #    tool, never the filesystem. stdio is untouched — see is_media_path_allowed.
    if not is_media_path_allowed(
        actor_type=actor_type, path=video_path, ingest_dir=deps.ingest_dir
    ):
        return to_tool_error(
            ValidationError(
                "video_path must live inside the server's ingest directory",
                details={
                    "video_path": video_path,
                    "suggestion": ingest_suggestion(
                        deps.ingest_dir,
                        video_path,
                        retry_note="Reusing the same idempotency_key on the retry is safe.",
                    ),
                },
            )
        )
    try:
        video_sha256 = sha256_file(video_path)
    except OSError as exc:
        return to_tool_error(
            ValidationError(
                f"video_path is not readable on the server: "
                f"{exc.strerror or exc}: {video_path}",
                details={
                    "video_path": video_path,
                    "os_error": exc.strerror or str(exc),
                    "suggestion": ingest_suggestion(
                        deps.ingest_dir,
                        video_path,
                        retry_note="Reusing the same idempotency_key on the retry is safe.",
                    ),
                },
            )
        )
    try:
        existing = lookup(
            engine,
            channel_alias=cfg.alias,
            idempotency_key=idempotency_key,
            video_sha256=video_sha256,
        )
    except IdempotencyConflict as exc:
        return to_tool_error(exc)
    if existing is not None:
        cached = json.loads(existing.result_json)
        cached["replay"] = True
        # A replay uploaded nothing, so it purged nothing — stated explicitly
        # rather than omitted, so the field is always present on success.
        cached["ingest_purged"] = False
        return ToolResultSuccess(data=cached)

    # 3. OAuth pre-flight (D2) — runs BEFORE the quota decrement on purpose. A
    #    dead grant must fail here, not after the 1600-unit charge: the upstream
    #    insert refreshes the access token first, and a dead refresh fails at
    #    Google's OAuth endpoint *before* videos.insert reaches the metered Data
    #    API — so charging quota would over-count the local ledger and throttle
    #    the channel early. live_probe=True runs the full refresh
    #    probe (missing-credential signal + credentials_for refresh, the same one
    #    check_oauth uses), shared with the other services via _common (audit #3).
    try:
        oauth_preflight(deps, cfg, live_probe=True)
    except ChannelOAuthExpired as exc:
        return to_tool_error(exc)

    # 4. Quota: seed the bucket then atomic check_and_decrement (D5). The ledger
    #    audits the throttle itself, with the ADR D3 payload and this caller's
    #    attribution — appending a second row here made the most audit-worthy
    #    tool the only one that double-counted. NOTE: the
    #    1600-unit charge lands here, BEFORE the upstream insert (step 5); a
    #    transient upstream 5xx after this point leaves the local ledger having
    #    counted units Google never billed (an accepted over-count — see the module
    #    docstring; audit #3, second half).
    try:
        outcome = charge_quota(deps, cfg, tool=_TOOL)
    except QuotaExceeded as exc:
        return to_tool_error(exc)

    # 5. Upstream insert (D9 client owns retry + span). Map failures to D8 codes.
    snippet: dict[str, Any] = {
        "title": metadata.title,
        "description": metadata.description,
        "tags": metadata.tags,
        "categoryId": metadata.category_id,
    }
    if metadata.default_language is not None:
        snippet["defaultLanguage"] = metadata.default_language
    if metadata.default_audio_language is not None:
        snippet["defaultAudioLanguage"] = metadata.default_audio_language
    status: dict[str, Any] = {
        "privacyStatus": privacy_status,
        "selfDeclaredMadeForKids": bool(metadata.made_for_kids),
        # Always sent explicitly: an omitted field would leave the Studio
        # "Altered content" question unanswered instead of answering "No".
        "containsSyntheticMedia": metadata.ai_disclosure,
    }
    if metadata.embeddable is not None:
        status["embeddable"] = metadata.embeddable
    if metadata.license is not None:
        status["license"] = metadata.license
    try:
        video_id = deps.youtube_for(cfg.alias).insert_video(
            snippet=snippet, status=status, media_path=video_path,
            notify_subscribers=notify_subscribers,
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    # 6. Audit video.uploaded with video_sha256 (D3 — no secrets, fingerprints).
    result_data: dict[str, Any] = {
        "video_id": video_id,
        "status_url": f"https://studio.youtube.com/video/{video_id}/edit",
        "replay": False,
    }
    append_event(
        engine,
        event_type=EventType.VIDEO_UPLOADED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={
            "video_id": video_id,
            "idempotency_key": idempotency_key,
            "ai_disclosure": metadata.ai_disclosure,
            "video_sha256": video_sha256,
        },
    )

    # 7. Idempotency store: persist the success envelope for replay (D6 internal TTL).
    #    First-writer-wins under concurrency (H2): if a racing same-key upload
    #    persisted its result between our lookup (step 2) and here, store() no-ops
    #    (ON CONFLICT) and returns False. Replay the winner's stored result rather
    #    than returning our own divergent envelope — one idempotency_key must map
    #    to exactly one result.
    inserted = store_idem(
        engine,
        channel_alias=cfg.alias,
        idempotency_key=idempotency_key,
        video_sha256=video_sha256,
        tool=_TOOL,
        result_json=json.dumps(result_data),
    )
    if not inserted:
        try:
            winner = lookup(
                engine,
                channel_alias=cfg.alias,
                idempotency_key=idempotency_key,
                video_sha256=video_sha256,
            )
        except IdempotencyConflict as exc:
            return to_tool_error(exc)
        if winner is not None:
            cached = json.loads(winner.result_json)
            cached["replay"] = True
            cached["ingest_purged"] = False
            return ToolResultSuccess(data=cached)

    # 8. Reclaim the staging file. Deliberately last: the result is
    #    already audited and persisted, so this only ever destroys a file whose
    #    upload is durably recorded. A replay returns above without reaching here
    #    — it uploaded nothing, so it must delete nothing. Only paths inside
    #    ingest_dir are touched; purge_ingest_source never raises.
    result_data["ingest_purged"] = purge_ingest_source(
        deps, cfg, path=video_path, tool=_TOOL, actor=actor
    )

    # 9. Quota soft-warning passthrough (Seam 12).
    return success_with_quota(result_data, outcome)
