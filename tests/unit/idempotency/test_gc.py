from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.db import make_engine
from tubekit.idempotency.ledger import gc_expired, store


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def test_gc_deletes_only_expired_rows(engine) -> None:  # type: ignore[no-untyped-def]
    # Seed the fresh row FIRST: store() reaps expired rows on the write path, so
    # storing old-then-fresh would leave nothing for the standalone gc to prove.
    # gc_expired remains the entry point for a server that sits idle past TTLs.
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="fresh-key-00001",
        video_sha256="cd" * 32,
        tool="upload_video",
        result_json="{}",
        now_unix=1748503800,
    )
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="old-key-000001",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json="{}",
        now_unix=1_000_000,
    )
    # now well past the old row's 24h TTL but inside the fresh row's.
    deleted = gc_expired(engine, now_unix=1748503800 + 10)
    assert deleted == 1
    with engine.connect() as conn:
        remaining = (
            conn.execute(text("SELECT idempotency_key FROM idempotency_ledger"))
            .scalars()
            .all()
        )
    assert remaining == ["fresh-key-00001"]


def test_gc_defaults_now_unix_to_clock(engine) -> None:  # type: ignore[no-untyped-def]
    # An ancient row (created in 1970) is unconditionally expired relative to the
    # real clock, so gc with the default now_unix must delete it.
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="ancient-key-001",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json="{}",
        now_unix=1_000_000,
    )
    deleted = gc_expired(engine)
    assert deleted == 1
    with engine.connect() as conn:
        count = conn.execute(
            text("SELECT COUNT(*) FROM idempotency_ledger")
        ).scalar_one()
    assert count == 0
