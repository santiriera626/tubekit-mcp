"""`tubekit db` — programmatic Alembic bootstrap for pip installs.

A wheel user has no repo checkout, no `alembic.ini` and no `migrations/`
directory: the packaged migrations under ``tubekit/migrations`` plus this
sub-app are the ONLY way they can create the schema (there is no
``create_all`` anywhere — Alembic is the single source of schema truth).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tubekit.cli.__main__ import app as root_app
from tubekit.cli.db import app as db_app

runner = CliRunner()

_HELP_ENV = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}


@pytest.fixture
def fresh_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point TUBEKIT_STATE_DB_PATH at a DB file that does not exist yet."""
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    return db_path


def _tables(db_path: Path) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    finally:
        conn.close()
    return {r[0] for r in rows}


def test_upgrade_bootstraps_fresh_db(fresh_db: Path) -> None:
    result = runner.invoke(db_app, ["upgrade"])
    assert result.exit_code == 0, result.output
    tables = _tables(fresh_db)
    assert "audit_events" in tables
    assert "alembic_version" in tables


def test_upgrade_twice_is_idempotent(fresh_db: Path) -> None:
    assert runner.invoke(db_app, ["upgrade"]).exit_code == 0
    before = _tables(fresh_db)
    result = runner.invoke(db_app, ["upgrade"])
    assert result.exit_code == 0, result.output
    assert _tables(fresh_db) == before


def test_current_reports_head_after_upgrade(fresh_db: Path) -> None:
    assert runner.invoke(db_app, ["upgrade"]).exit_code == 0
    result = runner.invoke(db_app, ["current"])
    assert result.exit_code == 0, result.output
    # The stamped revision must be at head — the "(head)" marker is Alembic's
    # own, so this stays true when a 0005 migration lands.
    assert "head" in result.output


def test_db_help_lists_both_commands() -> None:
    result = runner.invoke(root_app, ["db", "--help"], env=_HELP_ENV)
    assert result.exit_code == 0, result.output
    assert "upgrade" in result.stdout
    assert "current" in result.stdout


def test_root_help_lists_db() -> None:
    result = runner.invoke(root_app, ["--help"], env=_HELP_ENV)
    assert result.exit_code == 0
    assert "db" in result.stdout
