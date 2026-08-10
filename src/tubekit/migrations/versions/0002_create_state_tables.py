"""create remaining state tables

Revision ID: 0002
Revises: 0001
Create Date: 2026-05-28 12:01:00

"""
from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # --- OAuth refresh tokens (D2) ---
    op.execute(
        """
        CREATE TABLE oauth_credentials (
            channel_alias           TEXT PRIMARY KEY,
            channel_id              TEXT NOT NULL,
            gcp_project_id          TEXT NOT NULL,
            encrypted_refresh_token BLOB NOT NULL,
            encrypted_token_fp      TEXT NOT NULL,
            scopes                  TEXT NOT NULL,
            created_at              INTEGER NOT NULL,
            updated_at              INTEGER NOT NULL,
            revoked_at              INTEGER
        )
        """
    )

    # --- Quota (D5) ---
    op.execute(
        """
        CREATE TABLE quota_buckets (
            bucket_key             TEXT PRIMARY KEY,
            quota_per_day          INTEGER NOT NULL,
            units_used             INTEGER NOT NULL DEFAULT 0,
            last_reset_at_la_date  TEXT NOT NULL
        )
        """
    )
    op.execute(
        """
        CREATE TABLE quota_ledger (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            occurred_at     INTEGER NOT NULL,
            bucket_key      TEXT NOT NULL,
            channel_alias   TEXT NOT NULL,
            tool            TEXT NOT NULL,
            units           INTEGER NOT NULL,
            units_remaining INTEGER NOT NULL
        )
        """
    )
    op.execute("CREATE INDEX ix_quota_ledger_bucket ON quota_ledger(bucket_key)")
    op.execute("CREATE INDEX ix_quota_ledger_time ON quota_ledger(occurred_at)")

    # --- Idempotency (D6) ---
    op.execute(
        """
        CREATE TABLE idempotency_ledger (
            channel_alias       TEXT NOT NULL,
            idempotency_key     TEXT NOT NULL,
            video_sha256        TEXT NOT NULL,
            tool                TEXT NOT NULL,
            result_json         TEXT NOT NULL,
            created_at          INTEGER NOT NULL,
            expires_at          INTEGER NOT NULL,
            PRIMARY KEY (channel_alias, idempotency_key)
        )
        """
    )
    op.execute("CREATE INDEX ix_idempotency_expires ON idempotency_ledger(expires_at)")

    # --- API tokens (D7) ---
    op.execute(
        """
        CREATE TABLE api_tokens (
            token_id            TEXT PRIMARY KEY,
            name                TEXT NOT NULL,
            description         TEXT,
            sha256_token        TEXT NOT NULL UNIQUE,
            allowed_channels    TEXT NOT NULL,
            allowed_tools       TEXT NOT NULL,
            rate_limit_per_min  INTEGER,
            rate_limit_per_day  INTEGER,
            created_at          INTEGER NOT NULL,
            expires_at          INTEGER,
            last_used_at        INTEGER,
            revoked_at          INTEGER,
            revoked_reason      TEXT
        )
        """
    )
    op.execute("CREATE INDEX ix_api_tokens_active ON api_tokens(revoked_at)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS api_tokens")
    op.execute("DROP TABLE IF EXISTS idempotency_ledger")
    op.execute("DROP TABLE IF EXISTS quota_ledger")
    op.execute("DROP TABLE IF EXISTS quota_buckets")
    op.execute("DROP TABLE IF EXISTS oauth_credentials")
