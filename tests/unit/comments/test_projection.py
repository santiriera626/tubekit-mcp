"""Compact projection: omit-if-default, 280-char cut (spec §7)."""

from __future__ import annotations

from tubekit.comments import projection
from tubekit.comments.store import CommentRow


def _row(**overrides: object) -> CommentRow:
    base: dict[str, object] = {
        "comment_id": "c1",
        "channel_alias": "alpha",
        "video_id": "vidA",
        "author_name": "Ana",
        "author_channel_id": "UCviewer",
        "text": "hello",
        "like_count": 0,
        "published_at": 1_784_000_000,  # 2026-07-14T03:33:20Z
        "updated_at": 1_784_000_000,
        "total_reply_count": 0,
        "moderation_status": "published",
        "replied_by_us": False,
        "local_state": "unread",
        "reply_count_at_read": None,
        "state_changed_at": None,
        "first_seen_at": 1_784_000_000,
        "deleted_upstream": False,
    }
    base.update(overrides)
    return CommentRow(**base)  # type: ignore[arg-type]


def test_minimal_item_has_only_core_fields() -> None:
    item = projection.project_item(_row())
    assert set(item) == {"id", "author", "text", "published_at"}
    assert item["published_at"] == "2026-07-14"


def test_conditional_fields_appear_when_informative() -> None:
    item = projection.project_item(
        _row(
            like_count=3,
            total_reply_count=2,
            moderation_status="heldForReview",
            replied_by_us=True,
        ),
        video_title="Café",
        include_state=True,
    )
    assert item["likes"] == 3
    assert item["replies"] == 2
    assert item["moderation"] == "held"
    assert item["answered"] is True
    assert item["state"] == "unread"
    assert item["video_title"] == "Café"


def test_long_text_truncated_with_flag() -> None:
    item = projection.project_item(_row(text="x" * 300))
    assert len(item["text"]) == projection.TEXT_LIMIT
    assert item["truncated"] is True


def test_thread_projection_is_untruncated_full_iso() -> None:
    data = projection.project_thread(
        _row(text="x" * 300, total_reply_count=1),
        replies=[
            {
                "author": "Nos",
                "text": "thanks",
                "published_at": "2026-07-14T09:00:00Z",
                "is_ours": True,
            }
        ],
    )
    assert len(data["text"]) == 300
    assert data["published_at"].endswith("Z")
    assert data["replies"][0]["is_ours"] is True
