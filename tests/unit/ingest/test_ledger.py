from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.db import make_engine
from tubekit.ingest.ledger import (
    count_pending_unexpired,
    issue,
    lookup,
    mark_completed_if_pending,
    token_states,
)


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def test_issue_returns_plain_token_and_pending_record(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue(
        engine,
        channel_alias="alpha",
        filename="demo_video.mp4",
        size_bytes=5_400_000_000,
        video_sha256="ab" * 32,
        ttl_seconds=3600,
        now_unix=1_770_000_000,
    )
    assert issued.plain_token.startswith("ing_")
    assert len(issued.plain_token) >= 32  # 256-bit urlsafe secret
    rec = issued.record
    assert rec.channel_alias == "alpha"
    assert rec.filename == "demo_video.mp4"
    assert rec.size_bytes == 5_400_000_000
    assert rec.video_sha256 == "ab" * 32
    assert rec.status == "pending"
    assert rec.created_at == 1_770_000_000
    assert rec.expires_at == 1_770_000_000 + 3600
    assert rec.completed_at is None


def test_plain_token_is_never_stored(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue(
        engine,
        channel_alias="alpha",
        filename="v.mp4",
        size_bytes=10,
        video_sha256="cd" * 32,
        ttl_seconds=60,
        now_unix=1_770_000_000,
    )
    with engine.connect() as conn:
        row = conn.execute(text("SELECT * FROM ingest_uploads")).mappings().one()
    expected_sha = hashlib.sha256(issued.plain_token.encode()).hexdigest()
    assert row["sha256_token"] == expected_sha
    assert all(issued.plain_token not in str(v) for v in row.values())


def test_lookup_by_plain_token_roundtrip(engine) -> None:  # type: ignore[no-untyped-def]
    issued = issue(
        engine,
        channel_alias="alpha",
        filename="v.mp4",
        size_bytes=10,
        video_sha256="cd" * 32,
        ttl_seconds=60,
        now_unix=1_770_000_000,
    )
    rec = lookup(engine, plain_token=issued.plain_token)
    assert rec is not None
    assert rec.token_id == issued.record.token_id
    assert rec.filename == "v.mp4"


def test_lookup_unknown_token_returns_none(engine) -> None:  # type: ignore[no-untyped-def]
    assert lookup(engine, plain_token="ing_does-not-exist") is None


def test_lookup_returns_expired_and_completed_records_unfiltered(engine) -> None:  # type: ignore[no-untyped-def]
    # The HTTP handler distinguishes 404 (unknown) from 410 (expired) and
    # 409 (completed): lookup must therefore return the record either way.
    issued = issue(
        engine,
        channel_alias="alpha",
        filename="v.mp4",
        size_bytes=10,
        video_sha256="cd" * 32,
        ttl_seconds=60,
        now_unix=1_770_000_000,
    )
    mark_completed_if_pending(engine, token_id=issued.record.token_id, now_unix=1_770_000_030)
    rec = lookup(engine, plain_token=issued.plain_token)
    assert rec is not None
    assert rec.status == "completed"
    assert rec.completed_at == 1_770_000_030


def test_token_states_maps_every_row_to_status_and_expiry(engine) -> None:  # type: ignore[no-untyped-def]
    # The GC sweep reads this to tell resumable .part files from reclaimable ones.
    a = issue(engine, channel_alias="alpha", filename="a.mp4", size_bytes=10,
              video_sha256="ab" * 32, ttl_seconds=60, now_unix=1_770_000_000)
    b = issue(engine, channel_alias="alpha", filename="b.mp4", size_bytes=20,
              video_sha256="cd" * 32, ttl_seconds=120, now_unix=1_770_000_000)
    mark_completed_if_pending(engine, token_id=b.record.token_id, now_unix=1_770_000_050)

    states = token_states(engine)

    assert states[a.record.token_id] == ("pending", 1_770_000_000 + 60)
    assert states[b.record.token_id] == ("completed", 1_770_000_000 + 120)


def test_token_states_empty_when_no_uploads(engine) -> None:  # type: ignore[no-untyped-def]
    assert token_states(engine) == {}


def test_count_pending_unexpired_counts_only_live_pending(engine) -> None:  # type: ignore[no-untyped-def]
    # The disk-exhaustion guard (audit #4) caps how many pending-and-still-resumable
    # uploads can exist at once; completed and expired rows don't count toward it.
    now = 1_770_000_000
    issue(engine, channel_alias="alpha", filename="a.mp4", size_bytes=10,
          video_sha256="ab" * 32, ttl_seconds=600, now_unix=now)  # pending, live
    issue(engine, channel_alias="alpha", filename="b.mp4", size_bytes=10,
          video_sha256="ab" * 32, ttl_seconds=600, now_unix=now)  # pending, live
    issue(engine, channel_alias="alpha", filename="c.mp4", size_bytes=10,
          video_sha256="ab" * 32, ttl_seconds=10, now_unix=now)   # pending, will expire
    done = issue(engine, channel_alias="alpha", filename="d.mp4", size_bytes=10,
                 video_sha256="ab" * 32, ttl_seconds=600, now_unix=now)
    mark_completed_if_pending(engine, token_id=done.record.token_id, now_unix=now)

    # At now+30: a, b still live pending; c expired; d completed.
    assert count_pending_unexpired(engine, now_unix=now + 30) == 2


def test_count_pending_unexpired_zero_on_empty_ledger(engine) -> None:  # type: ignore[no-untyped-def]
    assert count_pending_unexpired(engine, now_unix=1_770_000_000) == 0


def test_mark_completed_if_pending_is_single_use(engine) -> None:  # type: ignore[no-untyped-def]
    # The atomic single-use gate: the first caller wins (True), any later caller
    # loses (False). This is the TOCTOU-safe replacement for a read-then-write.
    issued = issue(
        engine,
        channel_alias="alpha",
        filename="v.mp4",
        size_bytes=10,
        video_sha256="cd" * 32,
        ttl_seconds=60,
        now_unix=1_770_000_000,
    )
    tid = issued.record.token_id
    assert mark_completed_if_pending(engine, token_id=tid, now_unix=1_770_000_010) is True
    assert mark_completed_if_pending(engine, token_id=tid, now_unix=1_770_000_020) is False
    rec = lookup(engine, plain_token=issued.plain_token)
    assert rec is not None
    assert rec.status == "completed"
    assert rec.completed_at == 1_770_000_010  # the winner's timestamp, not overwritten
