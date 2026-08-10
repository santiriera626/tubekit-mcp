"""Shared fixtures for the audit unit suite.

Each test gets an isolated, fully-migrated SQLite file under a tmp_path so the
append-only RAISE triggers (migration 0001) and the real schema are present.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from tubekit.db import make_engine


@pytest.fixture
def engine(
    migrate_db: Callable[[str | Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Engine]:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    eng = make_engine(str(db_path))
    try:
        yield eng
    finally:
        eng.dispose()
