from __future__ import annotations

import json
from pathlib import Path

import pytest

from tubekit.db import make_engine
from tubekit.idempotency.ledger import lookup, store


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def test_first_call_has_no_prior_record(engine) -> None:  # type: ignore[no-untyped-def]
    assert (
        lookup(
            engine,
            channel_alias="alpha",
            idempotency_key="demo-track-04",
            video_sha256="ab" * 32,
            now_unix=1748503800,
        )
        is None
    )


def test_store_then_replay_returns_cached_result(engine) -> None:  # type: ignore[no-untyped-def]
    result = {"ok": True, "data": {"video_id": "vid123"}}
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="demo-track-04",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json=json.dumps(result),
        now_unix=1748503800,
    )
    replay = lookup(
        engine,
        channel_alias="alpha",
        idempotency_key="demo-track-04",
        video_sha256="ab" * 32,
        now_unix=1748503801,
    )
    assert replay is not None
    assert replay.replay is True
    assert json.loads(replay.result_json) == result
    # Plan 00 Seam 6: ReplayHit carries video_sha256 + created_at for Plan 04.
    assert replay.video_sha256 == "ab" * 32
    assert replay.created_at == 1748503800


def test_store_and_lookup_default_now_unix_to_clock(engine) -> None:  # type: ignore[no-untyped-def]
    # Omit now_unix so the clock.now_unix() default branch runs in both store and
    # lookup; the freshly stored row is well within its 24h TTL.
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="default-now-key",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json="{}",
    )
    replay = lookup(
        engine,
        channel_alias="alpha",
        idempotency_key="default-now-key",
        video_sha256="ab" * 32,
    )
    assert replay is not None
    assert replay.video_sha256 == "ab" * 32


def test_store_is_idempotent_on_duplicate_key(engine) -> None:  # type: ignore[no-untyped-def]
    # A concurrent double-submit reuses the same (channel_alias, idempotency_key).
    # The first store must win; the second must NOT raise IntegrityError (H2) — it
    # returns False to signal "another writer already persisted this key".
    inserted_first = store(
        engine,
        channel_alias="alpha",
        idempotency_key="concurrent-key-01",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json=json.dumps({"video_id": "first"}),
        now_unix=1748503800,
    )
    inserted_second = store(
        engine,
        channel_alias="alpha",
        idempotency_key="concurrent-key-01",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json=json.dumps({"video_id": "second"}),
        now_unix=1748503801,
    )
    assert inserted_first is True
    assert inserted_second is False
    # First writer wins: the original result is preserved, not overwritten.
    replay = lookup(
        engine,
        channel_alias="alpha",
        idempotency_key="concurrent-key-01",
        video_sha256="ab" * 32,
        now_unix=1748503802,
    )
    assert replay is not None
    assert json.loads(replay.result_json) == {"video_id": "first"}


def test_store_over_an_expired_row_persists_the_new_result(engine) -> None:  # type: ignore[no-untyped-def]
    """Past the TTL a reused key must regain idempotency, not lose it forever.

    The old ``ON CONFLICT DO NOTHING`` no-op'd against the stale PK (and
    ``gc_expired`` has no production caller): day-3 uploads with a day-1 key
    were never persisted, so every client retry re-uploaded a SECOND video —
    another 1600 quota units per retry, forever.
    """
    day1 = 1748503800
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="reused-after-ttl",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json=json.dumps({"video_id": "old"}),
        now_unix=day1,
    )
    day3 = day1 + 48 * 3600
    inserted = store(
        engine,
        channel_alias="alpha",
        idempotency_key="reused-after-ttl",
        video_sha256="cd" * 32,
        tool="upload_video",
        result_json=json.dumps({"video_id": "new"}),
        now_unix=day3,
    )
    assert inserted is True
    # The retry with the same key+sha now replays the new upload instead of
    # re-uploading a third video.
    replay = lookup(
        engine,
        channel_alias="alpha",
        idempotency_key="reused-after-ttl",
        video_sha256="cd" * 32,
        now_unix=day3 + 60,
    )
    assert replay is not None
    assert json.loads(replay.result_json) == {"video_id": "new"}


def test_store_reaps_expired_rows_in_its_own_write_transaction(engine) -> None:  # type: ignore[no-untyped-def]
    """The write path self-cleans: no unreachable timer required for GC.

    "Never inline" in the module docstring guards the READ path; store() already
    holds the write transaction, and the table is tiny (rows ~= uploads).
    """
    from sqlalchemy import text as sql_text

    day1 = 1748503800
    for i in range(3):
        store(
            engine,
            channel_alias="alpha",
            idempotency_key=f"old-key-{i:02d}",
            video_sha256="ab" * 32,
            tool="upload_video",
            result_json="{}",
            now_unix=day1,
        )
    day3 = day1 + 48 * 3600
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="fresh-key-01",
        video_sha256="cd" * 32,
        tool="upload_video",
        result_json="{}",
        now_unix=day3,
    )
    with engine.connect() as conn:
        remaining = conn.execute(
            sql_text("SELECT idempotency_key FROM idempotency_ledger ORDER BY 1")
        ).scalars().all()
    assert remaining == ["fresh-key-01"]


def test_expired_record_is_not_replayed(engine) -> None:  # type: ignore[no-untyped-def]
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="demo-track-04",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json="{}",
        now_unix=1748503800,
    )
    # 25h later -> past the 24h TTL.
    later = 1748503800 + 25 * 3600
    assert (
        lookup(
            engine,
            channel_alias="alpha",
            idempotency_key="demo-track-04",
            video_sha256="ab" * 32,
            now_unix=later,
        )
        is None
    )
