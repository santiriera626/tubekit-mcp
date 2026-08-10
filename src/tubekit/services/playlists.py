"""Playlist services: list / create / add / remove / reorder (ADR D5, D8).

Pure Python — no FastMCP. Every entry point follows the canonical precondition
order of ``services/_common.py``: resolve channel -> OAuth pre-flight -> quota.

**Why these do NOT run the compliance registry.** ``compliance_registry.evaluate``
scores a ``VideoMetadata``, and a playlist is not a video: it has no thumbnail, no
category, no tags and no synthetic-media declaration, so AI_DISCLOSURE_MISSING,
KIDS_FLAG_NOT_SET, THUMBNAIL_MISSING and TAGS_TOO_MANY_CHARS would all fire on a
perfectly valid list, and TITLE_TOO_LONG would apply the *video* ceiling (100) to
a resource whose real ceiling is 150. A gate that does not distinguish what it is
looking at ends up blocking exactly what it should let through. What IS enforced
here is the short list Google actually documents for playlists —
``playlistTitleRequired``, the privacyStatus enum, and the length/character
limits below — plus a non-negative position, because a negative one is a caller
bug, not a YouTube feature.

**Where those limits come from.** NOT the Data API reference, which states none
for either field — that is why an earlier version of this file claimed no limit
existed and validated nothing. They are in the YouTube Help page "Manage
playlists in YouTube Studio", https://support.google.com/youtube/answer/10232933:
150 characters for the title, 5000 for the description, and neither may contain
``<``, ``>`` or the U+2028 line separator. Searching only developers.google.com
is what made them look undocumented.
"""

from __future__ import annotations

from typing import get_args

from tubekit.audit.events import EventType
from tubekit.audit.log import append_event
from tubekit.models.envelope import ToolResult
from tubekit.models.video import PrivacyStatus
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    require_page_size,
    resolve_channel,
    success_with_quota,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_VALID_PRIVACY: tuple[str, ...] = get_args(PrivacyStatus)

# support.google.com/youtube/answer/10232933 — inclusive bounds: 150 is valid,
# 151 is not. An off-by-one here would block legitimate titles, which is worse
# than letting through one Google would have rejected anyway.
MAX_TITLE = 150
MAX_DESCRIPTION = 5000
# Same source. U+2028 written as an escape on purpose: as a literal it is
# invisible in the source and the first reformat could silently drop it.
REJECTED_CHARACTERS = ("<", ">", "\u2028")


def _check_text(value: str, field: str, limit: int) -> str:
    """Enforce the published length + character rules for one playlist field."""
    if len(value) > limit:
        raise ValidationError(
            f"{field} exceeds YouTube's {limit}-character limit ({len(value)} given)",
            details={field: len(value), "max": limit},
        )
    rejected = [c for c in REJECTED_CHARACTERS if c in value]
    if rejected:
        raise ValidationError(
            f"{field} contains characters YouTube rejects: "
            f"{[repr(c) for c in rejected]}",
            details={field: [repr(c) for c in rejected]},
        )
    return value


def _require(value: str, field: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValidationError(f"{field} must not be empty", details={field: value})
    return stripped


def _check_position(position: int | None) -> None:
    if position is not None and position < 0:
        raise ValidationError(
            "position must be >= 0", details={"position": position}
        )


# --------------------------------------------------------------------------- #
# Reads (1 unit)
# --------------------------------------------------------------------------- #


def run_list_playlists(
    *,
    deps: ServiceDeps,
    channel: str,
    page_size: int = 50,
    page_token: str | None = None,
    actor: tuple[str, str],
) -> ToolResult:
    try:
        require_page_size(page_size)
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool="list_playlists")
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        raw = deps.youtube_for(cfg.alias).list_playlists(
            page_size=page_size, page_token=page_token
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    items = [
        {
            "playlist_id": it["id"],
            "title": it.get("snippet", {}).get("title", ""),
            "description": it.get("snippet", {}).get("description", ""),
            "privacy_status": it.get("status", {}).get("privacyStatus", ""),
            "item_count": it.get("contentDetails", {}).get("itemCount", 0),
        }
        for it in raw.get("items", [])
    ]
    return success_with_quota(
        {"items": items, "next_page_token": raw.get("nextPageToken")}, outcome
    )


def run_list_playlist_items(
    *,
    deps: ServiceDeps,
    channel: str,
    playlist_id: str,
    page_size: int = 50,
    page_token: str | None = None,
    actor: tuple[str, str],
) -> ToolResult:
    try:
        require_page_size(page_size)
        cfg = resolve_channel(deps, channel)
        playlist_id = _require(playlist_id, "playlist_id")
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool="list_playlist_items")
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        raw = deps.youtube_for(cfg.alias).list_playlist_items(
            playlist_id=playlist_id, page_size=page_size, page_token=page_token
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    items = []
    for it in raw.get("items", []):
        snippet = it.get("snippet", {})
        items.append(
            {
                # The item id — the handle remove/reorder key off. Surfacing it
                # here is what keeps those two tools from needing an extra call.
                "playlist_item_id": it["id"],
                "video_id": snippet.get("resourceId", {}).get("videoId", ""),
                "title": snippet.get("title", ""),
                "position": snippet.get("position", 0),
                "privacy_status": it.get("status", {}).get("privacyStatus", ""),
            }
        )
    return success_with_quota(
        {"items": items, "next_page_token": raw.get("nextPageToken")}, outcome
    )


# --------------------------------------------------------------------------- #
# Writes (50 units) — outward-facing, audited
# --------------------------------------------------------------------------- #


def run_create_playlist(
    *,
    deps: ServiceDeps,
    channel: str,
    title: str,
    description: str = "",
    privacy_status: str = "private",
    actor: tuple[str, str],
) -> ToolResult:
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
        title = _check_text(_require(title, "title"), "title", MAX_TITLE)
        _check_text(description, "description", MAX_DESCRIPTION)
        if privacy_status not in _VALID_PRIVACY:
            raise ValidationError(
                f"privacy_status must be one of {list(_VALID_PRIVACY)}",
                details={"privacy_status": privacy_status},
            )
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool="create_playlist")
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        created = deps.youtube_for(cfg.alias).create_playlist(
            title=title, description=description, privacy_status=privacy_status
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    playlist_id = str(created["id"])
    append_event(
        deps.engine,
        event_type=EventType.PLAYLIST_CREATED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={
            "playlist_id": playlist_id,
            "title": title,
            "privacy_status": privacy_status,
        },
    )
    return success_with_quota(
        {
            "playlist_id": playlist_id,
            "title": title,
            "privacy_status": privacy_status,
            "url": f"https://www.youtube.com/playlist?list={playlist_id}",
        },
        outcome,
    )


def run_update_playlist(
    *,
    deps: ServiceDeps,
    channel: str,
    playlist_id: str,
    title: str | None = None,
    description: str | None = None,
    privacy_status: str | None = None,
    actor: tuple[str, str],
) -> ToolResult:
    """Patch a playlist's title / description / privacy.

    ``playlists.update`` REPLACES every part it receives, so a title-only patch
    that sent ``snippet`` without ``description`` would blank the description
    upstream — and a playlist description is packaging work, not a throwaway
    field. Hence read-merge-write: `get_playlist` first (1 unit, not billed
    separately — same convention as `update_metadata`, which also reads before
    writing), merge, then write the complete resource.

    ``None`` means "leave alone"; an empty string is a real value, so blanking a
    description on purpose stays possible.
    """
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
        playlist_id = _require(playlist_id, "playlist_id")
        if title is None and description is None and privacy_status is None:
            raise ValidationError(
                "set at least one of title, description or privacy_status",
                details={"playlist_id": playlist_id},
            )
        if title is not None:
            title = _check_text(_require(title, "title"), "title", MAX_TITLE)
        if description is not None:
            _check_text(description, "description", MAX_DESCRIPTION)
        if privacy_status is not None and privacy_status not in _VALID_PRIVACY:
            raise ValidationError(
                f"privacy_status must be one of {list(_VALID_PRIVACY)}",
                details={"privacy_status": privacy_status},
            )
        oauth_preflight(deps, cfg)
    except (ValidationError, ChannelOAuthExpired) as exc:
        return to_tool_error(exc)

    client = deps.youtube_for(cfg.alias)
    try:
        current = client.get_playlist(playlist_id=playlist_id)
    except UpstreamError as exc:
        return to_tool_error(exc)

    current_snippet = current.get("snippet", {})
    before = {
        "title": current_snippet.get("title", ""),
        "description": current_snippet.get("description", ""),
        "privacy_status": current.get("status", {}).get("privacyStatus", "private"),
    }
    after = {
        "title": before["title"] if title is None else title,
        "description": before["description"] if description is None else description,
        "privacy_status": (
            before["privacy_status"] if privacy_status is None else privacy_status
        ),
    }

    # Quota after the merge: a patch that turns out to be a no-op still costs the
    # write upstream, but a rejected input must not have cost anything.
    try:
        outcome = charge_quota(deps, cfg, tool="update_playlist")
    except QuotaExceeded as exc:
        return to_tool_error(exc)

    try:
        client.update_playlist(playlist_id=playlist_id, **after)
    except UpstreamError as exc:
        return to_tool_error(exc)

    changes = {
        field: {"before": before[field], "after": after[field]}
        for field in before
        if before[field] != after[field]
    }
    append_event(
        deps.engine,
        event_type=EventType.PLAYLIST_UPDATED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={"playlist_id": playlist_id, "fields_changed": changes},
    )
    return success_with_quota(
        {"playlist_id": playlist_id, "fields_changed": changes}, outcome
    )


def run_add_to_playlist(
    *,
    deps: ServiceDeps,
    channel: str,
    playlist_id: str,
    video_id: str,
    position: int | None = None,
    actor: tuple[str, str],
) -> ToolResult:
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
        playlist_id = _require(playlist_id, "playlist_id")
        video_id = _require(video_id, "video_id")
        _check_position(position)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool="add_to_playlist")
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        item = deps.youtube_for(cfg.alias).add_playlist_item(
            playlist_id=playlist_id, video_id=video_id, position=position
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    playlist_item_id = str(item["id"])
    final_position = item.get("snippet", {}).get("position")
    append_event(
        deps.engine,
        event_type=EventType.PLAYLIST_ITEM_ADDED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={
            "playlist_id": playlist_id,
            "video_id": video_id,
            "playlist_item_id": playlist_item_id,
            "position": final_position,
        },
    )
    return success_with_quota(
        {
            "playlist_item_id": playlist_item_id,
            "playlist_id": playlist_id,
            "video_id": video_id,
            "position": final_position,
        },
        outcome,
    )


def run_remove_from_playlist(
    *,
    deps: ServiceDeps,
    channel: str,
    playlist_item_id: str,
    actor: tuple[str, str],
) -> ToolResult:
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
        playlist_item_id = _require(playlist_item_id, "playlist_item_id")
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool="remove_from_playlist")
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        deps.youtube_for(cfg.alias).remove_playlist_item(
            playlist_item_id=playlist_item_id
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    append_event(
        deps.engine,
        event_type=EventType.PLAYLIST_ITEM_REMOVED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={"playlist_item_id": playlist_item_id},
    )
    return success_with_quota({"playlist_item_id": playlist_item_id, "removed": True}, outcome)


def run_reorder_playlist_item(
    *,
    deps: ServiceDeps,
    channel: str,
    playlist_id: str,
    playlist_item_id: str,
    video_id: str,
    position: int,
    actor: tuple[str, str],
) -> ToolResult:
    """Move an item to ``position``.

    ``playlist_id`` and ``video_id`` are required rather than looked up because
    ``playlistItems.update`` replaces the whole snippet and needs them resent
    (see ``YouTubeClient.move_playlist_item``). Resolving them here would mean a
    silent extra listing call — and a quota charge the caller never asked for.
    Both come straight out of ``list_playlist_items``.
    """
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
        playlist_id = _require(playlist_id, "playlist_id")
        playlist_item_id = _require(playlist_item_id, "playlist_item_id")
        video_id = _require(video_id, "video_id")
        _check_position(position)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool="reorder_playlist_item")
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    try:
        moved = deps.youtube_for(cfg.alias).move_playlist_item(
            playlist_item_id=playlist_item_id,
            playlist_id=playlist_id,
            video_id=video_id,
            position=position,
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    append_event(
        deps.engine,
        event_type=EventType.PLAYLIST_ITEM_MOVED,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload={
            "playlist_id": playlist_id,
            "playlist_item_id": playlist_item_id,
            "video_id": video_id,
            "position": position,
        },
    )
    return success_with_quota(
        {
            "playlist_item_id": playlist_item_id,
            "playlist_id": playlist_id,
            "position": moved.get("snippet", {}).get("position", position),
        },
        outcome,
    )
