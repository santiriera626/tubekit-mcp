"""create audit_events with RAISE triggers

Revision ID: 0001
Revises:
Create Date: 2026-05-28 12:00:00

"""
from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE audit_events (
            seq             INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at     INTEGER NOT NULL,
            event_type      TEXT NOT NULL,
            channel_alias   TEXT,
            channel_id      TEXT,
            actor_type      TEXT NOT NULL,
            actor_id        TEXT NOT NULL,
            payload_json    TEXT NOT NULL,
            prev_hash       TEXT NOT NULL,
            row_hash        TEXT NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
        BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END
        """
    )
    op.execute(
        """
        CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events
        BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END
        """
    )
    op.execute("CREATE INDEX ix_audit_events_event_type ON audit_events(event_type)")
    op.execute("CREATE INDEX ix_audit_events_channel ON audit_events(channel_alias)")
    op.execute("CREATE INDEX ix_audit_events_time ON audit_events(occurred_at)")


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
    op.execute("DROP TRIGGER IF EXISTS audit_events_no_delete")
    op.execute("DROP TABLE IF EXISTS audit_events")
