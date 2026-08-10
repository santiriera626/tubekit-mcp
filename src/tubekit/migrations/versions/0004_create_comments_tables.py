"""create comments mirror tables (spec 2026-07-14, comments inbox phase 1)

Revision ID: 0004
Revises: 0003
Create Date: 2026-07-14

"""
from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Mirror of top-level comment threads. `local_state` is the only column we
    # own; everything else is an API fact refreshed on every sync (spec §5).
    op.execute(
        """
        CREATE TABLE comments (
            comment_id          TEXT PRIMARY KEY,
            channel_alias       TEXT NOT NULL,
            video_id            TEXT NOT NULL,
            author_name         TEXT NOT NULL,
            author_channel_id   TEXT,
            text                TEXT NOT NULL,
            like_count          INTEGER NOT NULL DEFAULT 0,
            published_at        INTEGER NOT NULL,
            updated_at          INTEGER NOT NULL,
            total_reply_count   INTEGER NOT NULL DEFAULT 0,
            moderation_status   TEXT NOT NULL DEFAULT 'published',
            replied_by_us       INTEGER NOT NULL DEFAULT 0,
            local_state         TEXT NOT NULL DEFAULT 'unread',
            reply_count_at_read INTEGER,
            state_changed_at    INTEGER,
            first_seen_at       INTEGER NOT NULL,
            deleted_upstream    INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_comments_channel_state ON comments(channel_alias, local_state)"
    )
    op.execute(
        "CREATE INDEX ix_comments_channel_video ON comments(channel_alias, video_id)"
    )

    op.execute(
        """
        CREATE TABLE comments_sync_state (
            channel_alias   TEXT PRIMARY KEY,
            last_synced_at  INTEGER NOT NULL,
            threads_seen    INTEGER NOT NULL,
            truncated       INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    op.execute(
        """
        CREATE TABLE comments_video_cache (
            video_id        TEXT PRIMARY KEY,
            channel_alias   TEXT NOT NULL,
            title           TEXT NOT NULL,
            cached_at       INTEGER NOT NULL
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS comments_video_cache")
    op.execute("DROP TABLE IF EXISTS comments_sync_state")
    op.execute("DROP TABLE IF EXISTS comments")
