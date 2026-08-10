from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tubekit.cli.__main__ import app
from tubekit.db import make_engine
from tubekit.ingest.ledger import issue, mark_completed_if_pending

runner = CliRunner()
_DAY = 86_400


@pytest.fixture
def migrated_db(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return db_path


@pytest.fixture
def ingest_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "ingest"
    (d / ".staging").mkdir(parents=True)
    monkeypatch.setenv("TUBEKIT_INGEST_DIR", str(d))
    return d


def _aged(path: Path, *, days: int) -> None:
    import time

    mtime = time.time() - days * _DAY
    os.utime(path, (mtime, mtime))


def test_gc_no_ingest_dir_exits_clean(migrated_db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TUBEKIT_INGEST_DIR", raising=False)
    result = runner.invoke(app, ["ingest", "gc"])
    assert result.exit_code == 0
    assert "No ingest directory" in result.stdout


def test_gc_retention_days_zero_is_rejected(migrated_db: Path, ingest_dir: Path) -> None:
    # M14: --retention-days 0 makes "older than 0 days" match ALL published media
    # (age >= 0), so --apply would irrecoverably delete every file, including ones
    # just uploaded. It must be rejected by validation, not executed.
    recent = ingest_dir / "keep_me.mp4"
    recent.write_bytes(b"video-bytes")
    _aged(recent, days=1)  # only 1 day old — must never be purged
    result = runner.invoke(app, ["ingest", "gc", "--retention-days", "0", "--apply"])
    assert result.exit_code != 0  # rejected by validation, never ran apply_gc
    assert recent.exists()  # the file was not deleted


def test_gc_dry_run_lists_but_keeps_files(migrated_db: Path, ingest_dir: Path) -> None:
    stale = ingest_dir / "old.mp4"
    stale.write_bytes(b"video-bytes")
    _aged(stale, days=30)
    orphan = ingest_dir / ".staging" / "ingu_orphan.part"
    orphan.write_bytes(b"x")

    result = runner.invoke(app, ["ingest", "gc"])

    assert result.exit_code == 0
    assert "Would reclaim" in result.stdout
    assert "old.mp4" in result.stdout
    assert "ingu_orphan.part" in result.stdout
    assert stale.exists() and orphan.exists()  # dry-run deletes nothing


def test_gc_apply_deletes_orphans_and_stale_but_keeps_live(
    migrated_db: Path, ingest_dir: Path
) -> None:
    # A live, still-pending+unexpired token must survive --apply.
    live = issue(
        make_engine(str(migrated_db)), channel_alias="alpha", filename="live.mp4",
        size_bytes=10, video_sha256="ab" * 32, ttl_seconds=3600,
    )
    live_part = ingest_dir / ".staging" / f"{live.record.token_id}.part"
    live_part.write_bytes(b"partial")

    completed = issue(
        make_engine(str(migrated_db)), channel_alias="alpha", filename="done.mp4",
        size_bytes=10, video_sha256="cd" * 32, ttl_seconds=3600,
    )
    mark_completed_if_pending(make_engine(str(migrated_db)), token_id=completed.record.token_id)
    dead_part = ingest_dir / ".staging" / f"{completed.record.token_id}.part"
    dead_part.write_bytes(b"leftover")

    stale = ingest_dir / "old.mp4"
    stale.write_bytes(b"video-bytes")
    _aged(stale, days=30)
    fresh = ingest_dir / "recent.mp4"
    fresh.write_bytes(b"video-bytes")
    _aged(fresh, days=1)

    result = runner.invoke(app, ["ingest", "gc", "--apply"])

    assert result.exit_code == 0
    assert "Removed" in result.stdout
    assert not stale.exists()       # stale published — gone
    assert not dead_part.exists()   # completed token's .part — gone
    assert live_part.exists()       # resumable upload — kept
    assert fresh.exists()           # within retention — kept
