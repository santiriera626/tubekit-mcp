"""SQLite engine factory (ADR D2, D11).

We use SQLAlchemy Core (no ORM): schema migrations via Alembic and explicit
SQL/Core constructs throughout the persistence layer.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Connection, create_engine, event
from sqlalchemy.engine import Engine


def make_engine(db_path: str, *, busy_timeout_ms: int = 5000) -> Engine:
    """Build an Engine configured for WAL mode, foreign keys and a busy timeout.

    ``busy_timeout_ms`` is how long a writer waits for the lock before raising
    ``SQLITE_BUSY`` (audit #26). The default matches the implicit pysqlite default;
    the long-running server passes ``settings.sqlite_busy_timeout_ms`` so the wait
    is tunable once thread offload (audit #1) enables real write concurrency.
    """
    url = f"sqlite+pysqlite:///{db_path}"
    engine = create_engine(url, future=True)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        cur.close()

    return engine


@contextmanager
def transaction(engine: Engine) -> Iterator[Connection]:
    """Open a `BEGIN IMMEDIATE` transaction (writer-exclusive)."""
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
