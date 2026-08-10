"""Engine factory pragmas (tubekit.db.make_engine).

Audit finding #26 (2026-06-15): no explicit SQLite ``busy_timeout`` — a latent
``SQLITE_BUSY`` surface once thread offload (audit #1) enables true write
concurrency. The timeout is now set explicitly and configurably.
"""

from __future__ import annotations

from pathlib import Path

from tubekit.db import make_engine


def test_make_engine_sets_busy_timeout_from_arg(tmp_path: Path) -> None:
    engine = make_engine(str(tmp_path / "t.db"), busy_timeout_ms=1234)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 1234


def test_make_engine_busy_timeout_default_is_5000(tmp_path: Path) -> None:
    # The default matches the implicit pysqlite default, so behaviour is unchanged
    # for callers that do not pass the arg — but it is now explicit and visible.
    engine = make_engine(str(tmp_path / "t.db"))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA busy_timeout").scalar() == 5000


def test_make_engine_keeps_wal_and_foreign_keys(tmp_path: Path) -> None:
    # Regression: adding busy_timeout must not drop the existing pragmas.
    engine = make_engine(str(tmp_path / "t.db"))
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
        assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
