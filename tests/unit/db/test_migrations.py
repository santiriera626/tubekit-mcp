from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from tubekit.db import make_engine, transaction


@pytest.fixture
def alembic_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite+pysqlite:///{db_path}")
    return cfg


def test_audit_events_table_created(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "0001")
    engine = make_engine(str(tmp_path / "state.db"))
    insp = inspect(engine)
    assert "audit_events" in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("audit_events")}
    assert {
        "seq",
        "occurred_at",
        "event_type",
        "channel_alias",
        "channel_id",
        "actor_type",
        "actor_id",
        "payload_json",
        "prev_hash",
        "row_hash",
    } <= cols


def test_audit_events_rejects_update(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "0001")
    engine = make_engine(str(tmp_path / "state.db"))
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO audit_events
                (occurred_at, event_type, actor_type, actor_id, payload_json, prev_hash, row_hash)
                VALUES (1, 'test.event', 'stdio', 'local', '{}', :p, :r)
                """
            ),
            {"p": "0" * 64, "r": "a" * 64},
        )
    with engine.connect() as conn:
        with pytest.raises(Exception) as exc:
            conn.execute(text("UPDATE audit_events SET event_type='x' WHERE seq=1"))
        assert "append-only" in str(exc.value).lower()


def test_audit_events_rejects_delete(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "0001")
    engine = make_engine(str(tmp_path / "state.db"))
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO audit_events
                (occurred_at, event_type, actor_type, actor_id, payload_json, prev_hash, row_hash)
                VALUES (1, 'test.event', 'stdio', 'local', '{}', :p, :r)
                """
            ),
            {"p": "0" * 64, "r": "a" * 64},
        )
    with engine.connect() as conn:
        with pytest.raises(Exception) as exc:
            conn.execute(text("DELETE FROM audit_events WHERE seq=1"))
        assert "append-only" in str(exc.value).lower()


def test_state_tables_created(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "head")
    engine = make_engine(str(tmp_path / "state.db"))
    insp = inspect(engine)
    names = set(insp.get_table_names())
    assert {
        "audit_events",
        "oauth_credentials",
        "quota_buckets",
        "quota_ledger",
        "idempotency_ledger",
        "api_tokens",
    } <= names


def test_oauth_credentials_columns(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "head")
    engine = make_engine(str(tmp_path / "state.db"))
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("oauth_credentials")}
    assert {
        "channel_alias",
        "channel_id",
        "gcp_project_id",
        "encrypted_refresh_token",
        "encrypted_token_fp",
        "scopes",
        "created_at",
        "updated_at",
        "revoked_at",
    } <= cols


def test_api_tokens_unique_hash(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "head")
    engine = make_engine(str(tmp_path / "state.db"))
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO api_tokens
                (token_id, name, sha256_token, allowed_channels, allowed_tools, created_at)
                VALUES ('id1', 'demo', :h, '["*"]', '["*"]', 1)
                """
            ),
            {"h": "h" * 64},
        )
    with engine.connect() as conn:
        with pytest.raises(Exception):
            conn.execute(
                text(
                    """
                    INSERT INTO api_tokens
                    (token_id, name, sha256_token, allowed_channels, allowed_tools, created_at)
                    VALUES ('id2', 'demo2', :h, '["*"]', '["*"]', 2)
                    """
                ),
                {"h": "h" * 64},
            )


def test_idempotency_ledger_pk(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "head")
    engine = make_engine(str(tmp_path / "state.db"))
    insp = inspect(engine)
    pk = insp.get_pk_constraint("idempotency_ledger")
    assert set(pk["constrained_columns"]) == {"channel_alias", "idempotency_key"}


def test_transaction_commits_on_success(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "head")
    engine = make_engine(str(tmp_path / "state.db"))
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO audit_events
                (occurred_at, event_type, actor_type, actor_id, payload_json, prev_hash, row_hash)
                VALUES (1, 'tx.commit', 'stdio', 'local', '{}', :p, :r)
                """
            ),
            {"p": "0" * 64, "r": "a" * 64},
        )
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
    assert rows == 1


def test_transaction_rolls_back_on_error(alembic_config: Config, tmp_path: Path) -> None:
    command.upgrade(alembic_config, "head")
    engine = make_engine(str(tmp_path / "state.db"))
    with pytest.raises(RuntimeError):
        with transaction(engine) as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO audit_events
                    (occurred_at, event_type, actor_type, actor_id, payload_json, prev_hash, row_hash)
                    VALUES (1, 'tx.rollback', 'stdio', 'local', '{}', :p, :r)
                    """
                ),
                {"p": "0" * 64, "r": "a" * 64},
            )
            raise RuntimeError("boom")
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
    assert rows == 0
