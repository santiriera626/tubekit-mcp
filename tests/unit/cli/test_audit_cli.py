from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tubekit.audit.events import video_uploaded
from tubekit.audit.log import append_event
from tubekit.cli.audit import app as audit_app
from tubekit.db import make_engine

runner = CliRunner()


@pytest.fixture
def migrated_db(
    migrate_db: Callable[[str | Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return db_path


def _seed(db_path: Path, n: int) -> None:
    engine = make_engine(str(db_path))
    for i in range(n):
        et, payload = video_uploaded(
            video_id=f"v{i}", idempotency_key=f"k{i}", ai_disclosure=True,
            video_sha256=f"{i:064d}",
        )
        append_event(
            engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
            channel_alias="alpha", channel_id="UC1234567890",
            occurred_at=1_748_000_000_000_000_000 + i,
        )
    engine.dispose()


def test_verify_ok_exits_zero(migrated_db: Path) -> None:
    _seed(migrated_db, 5)
    result = runner.invoke(audit_app, ["verify"])
    assert result.exit_code == 0
    assert "ok" in result.stdout.lower()


def test_verify_tampered_exits_nonzero_and_prints_seq(migrated_db: Path) -> None:
    _seed(migrated_db, 5)
    raw = sqlite3.connect(str(migrated_db))
    raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
    raw.execute("UPDATE audit_events SET payload_json='{\"x\":1}' WHERE seq=3")
    raw.commit()
    raw.close()

    result = runner.invoke(audit_app, ["verify"])
    assert result.exit_code != 0
    assert "3" in result.stdout


def test_export_jsonl(migrated_db: Path, tmp_path: Path) -> None:
    _seed(migrated_db, 4)
    out = tmp_path / "out.jsonl"
    result = runner.invoke(
        audit_app,
        ["export", "--from", "2025-01-01", "--to", "2026-12-31",
         "--format", "jsonl", "--out", str(out)],
    )
    assert result.exit_code == 0
    assert out.exists()
    assert len(out.read_text().splitlines()) == 4
    assert json.loads(out.read_text().splitlines()[0])["seq"] == 1


def test_export_csv(migrated_db: Path, tmp_path: Path) -> None:
    _seed(migrated_db, 4)
    out = tmp_path / "out.csv"
    result = runner.invoke(
        audit_app,
        ["export", "--from", "2025-01-01", "--to", "2026-12-31",
         "--format", "csv", "--out", str(out)],
    )
    assert result.exit_code == 0
    assert out.read_text().splitlines()[0].startswith("seq,")


def test_seal_creates_artifacts_and_exits_zero(migrated_db: Path, tmp_path: Path) -> None:
    _seed(migrated_db, 4)
    result = runner.invoke(
        audit_app, ["seal", "--from-seq", "1", "--to-seq", "4", "--out-dir", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert (tmp_path / "audit_seg_0.jsonl.zst").exists()
    assert (tmp_path / "audit_seg_0.jsonl.zst.sha256").exists()
    assert "segment_master_hash" in result.stdout or "sealed" in result.stdout.lower()


# --- verify-segments (audit 2026-07-31 #6) ---------------------------------


def _seal_into(db_path: Path, out_dir: Path, *, to_seq: int) -> None:
    from tubekit.audit.seal import seal_segment

    engine = make_engine(str(db_path))
    try:
        seal_segment(engine, segment_index=0, from_seq=1, to_seq=to_seq, out_dir=out_dir)
    finally:
        engine.dispose()


def test_verify_segments_exits_zero_when_artifact_and_db_agree(
    migrated_db: Path, tmp_path: Path
) -> None:
    _seed(migrated_db, 3)
    out = tmp_path / "segments"
    _seal_into(migrated_db, out, to_seq=3)

    result = runner.invoke(audit_app, ["verify-segments", "--dir", str(out)])

    assert result.exit_code == 0
    assert "1 segment(s) match" in result.stdout


def test_verify_segments_exits_non_zero_when_the_db_lost_rows(
    migrated_db: Path, tmp_path: Path
) -> None:
    _seed(migrated_db, 3)
    out = tmp_path / "segments"
    _seal_into(migrated_db, out, to_seq=3)

    raw = sqlite3.connect(str(migrated_db))
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_delete")
        raw.execute("DELETE FROM audit_events WHERE seq = 2")
        raw.commit()
    finally:
        raw.close()

    result = runner.invoke(audit_app, ["verify-segments", "--dir", str(out)])

    assert result.exit_code == 1
    assert "FAIL" in result.stdout


def test_verify_segments_exits_non_zero_when_the_directory_is_empty(
    migrated_db: Path, tmp_path: Path
) -> None:
    """A missing artifact is the failure mode this command exists for; exiting 0
    on "found nothing" would make a scripted check pass forever."""
    empty = tmp_path / "nothing"
    empty.mkdir()

    result = runner.invoke(audit_app, ["verify-segments", "--dir", str(empty)])

    assert result.exit_code == 1
