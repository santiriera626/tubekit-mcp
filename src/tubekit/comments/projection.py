"""Context-frugal projections (spec 2026-07-14 §7): plain dicts, omit-if-default."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tubekit.comments.store import CommentRow

TEXT_LIMIT = 280

# The sync engine only stores published/heldForReview/likelySpam (sync._PASSES),
# so no other status reaches here; the `.get(status, status)` default already
# passes any unmapped status through verbatim.
_MODERATION_SHORT = {"heldForReview": "held", "likelySpam": "spam"}


def iso_utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_date(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d")


def project_item(
    row: CommentRow, *, video_title: str | None = None, include_state: bool = False
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": row.comment_id,
        "author": row.author_name,
        "text": row.text[:TEXT_LIMIT],
        "published_at": iso_date(row.published_at),
    }
    if len(row.text) > TEXT_LIMIT:
        item["truncated"] = True
    if row.like_count:
        item["likes"] = row.like_count
    if row.total_reply_count:
        item["replies"] = row.total_reply_count
    if row.moderation_status != "published":
        item["moderation"] = _MODERATION_SHORT.get(row.moderation_status, row.moderation_status)
    if row.replied_by_us:
        item["answered"] = True
    if include_state:
        item["state"] = row.local_state
    if video_title is not None:
        item["video_title"] = video_title
    return item


def project_thread(row: CommentRow, replies: list[dict[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": row.comment_id,
        "video_id": row.video_id,
        "author": row.author_name,
        "text": row.text,  # full, untruncated — this IS the drill-down
        "published_at": iso_utc(row.published_at),
        "likes": row.like_count,
        "total_reply_count": row.total_reply_count,
        "state": row.local_state,
        "replies": replies,
    }
    if row.moderation_status != "published":
        data["moderation"] = _MODERATION_SHORT.get(row.moderation_status, row.moderation_status)
    if row.replied_by_us:
        data["answered"] = True
    return data
