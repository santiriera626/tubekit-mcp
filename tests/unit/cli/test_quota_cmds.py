from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import text
from typer.testing import CliRunner

from tubekit.cli.__main__ import app
from tubekit.db import make_engine, transaction

runner = CliRunner()


@pytest.fixture
def state_db(
    migrate_db: Callable[[str | Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    engine = make_engine(str(db_path))
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO quota_buckets
                (bucket_key, quota_per_day, units_used, last_reset_at_la_date)
                VALUES ('gcp-demo-project-prod#data', 10000, 1600, '2026-05-29')
                """
            )
        )
        conn.execute(
            text(
                "INSERT INTO quota_ledger "
                "(occurred_at, bucket_key, channel_alias, tool, units, units_remaining) "
                "VALUES (1, 'gcp-demo-project-prod#data', 'alpha', 'upload_video', 1600, 8400)"
            )
        )
    return db_path


def test_quota_status_shows_bucket_and_attribution(state_db: Path) -> None:
    result = runner.invoke(app, ["quota", "status"])
    assert result.exit_code == 0
    assert "gcp-demo-project-prod#data" in result.stdout
    assert "alpha" in result.stdout
    assert "1600" in result.stdout


def test_quota_status_empty_db_is_graceful(
    migrate_db: Callable[[str | Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    result = runner.invoke(app, ["quota", "status"])
    assert result.exit_code == 0
    assert "no quota buckets" in result.stdout.lower()
