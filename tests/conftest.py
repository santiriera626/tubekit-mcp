"""Shared pytest fixtures."""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config


@pytest.fixture
def freeze_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin time.time() to a deterministic value for tests that touch timestamps."""
    fixed = 1748448000  # 2026-05-28T12:00:00Z
    monkeypatch.setattr("time.time", lambda: fixed)


@pytest.fixture(scope="session")
def _migrated_db_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Build the fully-migrated schema ONCE per test session.

    Re-running ``alembic upgrade head`` per test was the dominant cost of the
    unit suite (~0.2s per DB fixture). Per-test fixtures copy this template
    file instead (a few ms) — see ``migrate_db``.
    """
    template = tmp_path_factory.mktemp("schema") / "template.db"
    # alembic/env.py resolves the DB path from Settings().state_db_path
    # (TUBEKIT_STATE_DB_PATH), NOT the cfg URL — so point it at the template.
    prev = os.environ.get("TUBEKIT_STATE_DB_PATH")
    os.environ["TUBEKIT_STATE_DB_PATH"] = str(template)
    try:
        command.upgrade(Config("alembic.ini"), "head")
    finally:
        if prev is None:
            os.environ.pop("TUBEKIT_STATE_DB_PATH", None)
        else:
            os.environ["TUBEKIT_STATE_DB_PATH"] = prev
    return template


@pytest.fixture
def migrate_db(_migrated_db_template: Path) -> Callable[[str | Path], None]:
    """Return ``migrate(db_path)``: stamp a fresh, fully-migrated schema at
    ``db_path`` by copying the session template. A fast drop-in replacement for
    ``command.upgrade(cfg, "head")`` in per-test DB fixtures."""

    def _migrate(db_path: str | Path) -> None:
        shutil.copyfile(_migrated_db_template, db_path)

    return _migrate
