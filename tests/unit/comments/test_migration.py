"""Migration 0004 creates the comments-mirror tables (spec 2026-07-14 §5)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path


def test_0004_creates_comments_tables(
    migrate_db: Callable[[str | Path], None], tmp_path: Path
) -> None:
    db_path = tmp_path / "state.db"
    migrate_db(db_path)
    with sqlite3.connect(db_path) as conn:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert {"comments", "comments_sync_state", "comments_video_cache"} <= tables


def test_comments_columns_match_spec(
    migrate_db: Callable[[str | Path], None], tmp_path: Path
) -> None:
    db_path = tmp_path / "state.db"
    migrate_db(db_path)
    with sqlite3.connect(db_path) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(comments)")}
    assert cols == {
        "comment_id", "channel_alias", "video_id", "author_name",
        "author_channel_id", "text", "like_count", "published_at", "updated_at",
        "total_reply_count", "moderation_status", "replied_by_us", "local_state",
        "reply_count_at_read", "state_changed_at", "first_seen_at",
        "deleted_upstream",
    }
