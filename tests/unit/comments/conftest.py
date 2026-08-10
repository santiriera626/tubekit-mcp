from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy.engine import Engine

from tubekit.db import make_engine


@pytest.fixture
def engine(
    migrate_db: Callable[[str | Path], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Engine:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))
