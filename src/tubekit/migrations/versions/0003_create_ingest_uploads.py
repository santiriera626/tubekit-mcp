"""create ingest_uploads table

Revision ID: 0003
Revises: 0002
Create Date: 2026-06-13 09:00:00

"""
from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- Brokered media ingest (request_ingest_upload + PUT /ingest/<token>) ---
    # One row per issued one-time upload URL. The plain token is never stored:
    # only its sha256, mirroring api_tokens (D7).
    op.execute(
        """
        CREATE TABLE ingest_uploads (
            token_id        TEXT PRIMARY KEY,
            sha256_token    TEXT NOT NULL UNIQUE,
            channel_alias   TEXT NOT NULL,
            filename        TEXT NOT NULL,
            size_bytes      INTEGER NOT NULL,
            video_sha256    TEXT NOT NULL,
            status          TEXT NOT NULL DEFAULT 'pending',
            created_at      INTEGER NOT NULL,
            expires_at      INTEGER NOT NULL,
            completed_at    INTEGER
        )
        """
    )
    op.execute("CREATE INDEX ix_ingest_uploads_expires ON ingest_uploads(expires_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ingest_uploads")
