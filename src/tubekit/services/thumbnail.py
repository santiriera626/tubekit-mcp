"""run_set_thumbnail service (ADR §3.3, D5, D8). Pure Python — no FastMCP."""

from __future__ import annotations

from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.clock import now_unix
from tubekit.models.envelope import ToolResult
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
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_TOOL = "set_thumbnail"


def run_set_thumbnail(
    *,
    deps: ServiceDeps,
    channel: str,
    video_id: str,
    thumbnail_path: str,
    actor: tuple[str, str],
) -> ToolResult:
    engine = deps.engine
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
    except ValidationError as exc:
        return to_tool_error(exc)

    # Read+hash the thumbnail BEFORE charging quota. The server only sees its own
    # disk, so a client-local path must surface as validation_error (with the
    # ingest suggestion) instead of leaking a raw OSError as a JSON-RPC internal
    # error — and a path the server can't read must not burn the 50-unit Data-v3
    # charge before any work is done. (Same root cause as upload_video, PR #12.)
    # Same filesystem fence as upload_video (audit #2): an HTTP token's scope
    # authorizes a channel and a tool, not a path. set_thumbnail reads the file
    # and ships it upstream exactly as upload does, so it needs the same door.
    if not is_media_path_allowed(
        actor_type=actor_type, path=thumbnail_path, ingest_dir=deps.ingest_dir
    ):
        return to_tool_error(
            ValidationError(
                "thumbnail_path must live inside the server's ingest directory",
                details={
                    "thumbnail_path": thumbnail_path,
                    "suggestion": ingest_suggestion(deps.ingest_dir, thumbnail_path),
                },
            )
        )
    try:
        thumbnail_sha256 = sha256_file(thumbnail_path)
    except OSError as exc:
        return to_tool_error(
            ValidationError(
                f"thumbnail_path is not readable on the server: "
                f"{exc.strerror or exc}: {thumbnail_path}",
                details={
                    "thumbnail_path": thumbnail_path,
                    "os_error": exc.strerror or str(exc),
                    "suggestion": ingest_suggestion(deps.ingest_dir, thumbnail_path),
                },
            )
        )

    # Canonical precondition order (audit #3): OAuth liveness before quota charge.
    try:
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool=_TOOL)
    except (ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        deps.youtube_for(cfg.alias).set_thumbnail(
            video_id=video_id, thumbnail_path=thumbnail_path
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    set_at = now_unix()
    append_event(
        engine,
        event_type=EventType.VIDEO_THUMBNAIL_SET,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={"video_id": video_id, "thumbnail_sha256": thumbnail_sha256},
    )
    # Reclaim the staging file once YouTube has the image. Only
    # paths inside ingest_dir are touched, so a reusable brand asset living
    # elsewhere on the server survives; never raises.
    data: dict[str, object] = {
        "thumbnail_sha256": thumbnail_sha256,
        "set_at_unix": set_at,
        "ingest_purged": purge_ingest_source(
            deps, cfg, path=thumbnail_path, tool=_TOOL, actor=actor
        ),
    }
    return success_with_quota(data, outcome)
