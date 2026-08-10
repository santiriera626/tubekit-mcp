"""collect_gc_targets / apply_gc: the brokered-ingest disk reclaimer.

Two retention clocks over <ingest_dir>:
  * staged `.part` files in `.staging/` — purge once the token is no longer
    resumable (unknown, expired, or already completed); keep only the `.part`
    of a still-pending, not-yet-expired token (a live resumable upload).
  * published media at the top level — purge once older than the retention
    window (it was consumed by upload_video long ago).
The function is pure (filesystem + injected token states in, plan out); apply_gc
performs the deletions and tolerates files that raced away.
"""

from __future__ import annotations

import os
from pathlib import Path

from tubekit.ingest.ledger import STATUS_COMPLETED, STATUS_PENDING
from tubekit.services.ingest_gc import apply_gc, collect_gc_targets

_NOW = 1_000_000_000
_DAY = 86_400


def _staged(ingest_dir: Path, token_id: str, *, body: bytes = b"x") -> Path:
    staging = ingest_dir / ".staging"
    staging.mkdir(exist_ok=True)
    p = staging / f"{token_id}.part"
    p.write_bytes(body)
    return p


def _published(ingest_dir: Path, name: str, *, age_days: int, body: bytes = b"video") -> Path:
    p = ingest_dir / name
    p.write_bytes(body)
    mtime = _NOW - age_days * _DAY
    os.utime(p, (mtime, mtime))
    return p


def _reasons(report) -> dict[str, str]:  # type: ignore[no-untyped-def]
    return {os.path.basename(t.path): t.reason for t in report.targets}


def test_orphan_part_with_no_ledger_row_is_purged(tmp_path: Path) -> None:
    _staged(tmp_path, "ingu_dead")
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states={}, published_retention_seconds=14 * _DAY
    )
    assert _reasons(report) == {"ingu_dead.part": "orphan_part"}


def test_part_of_expired_pending_token_is_purged(tmp_path: Path) -> None:
    _staged(tmp_path, "ingu_exp")
    states = {"ingu_exp": (STATUS_PENDING, _NOW - 10)}  # expired 10s ago
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states=states, published_retention_seconds=14 * _DAY
    )
    assert "ingu_exp.part" in _reasons(report)


def test_part_of_completed_token_is_purged(tmp_path: Path) -> None:
    # A completed upload was os.replace'd to the published path; any lingering
    # .part is dead weight.
    _staged(tmp_path, "ingu_done")
    states = {"ingu_done": (STATUS_COMPLETED, _NOW + 9999)}
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states=states, published_retention_seconds=14 * _DAY
    )
    assert "ingu_done.part" in _reasons(report)


def test_part_of_active_pending_token_is_kept(tmp_path: Path) -> None:
    # Still resumable: pending and not yet expired — must NOT be purged.
    _staged(tmp_path, "ingu_live")
    states = {"ingu_live": (STATUS_PENDING, _NOW + 3600)}
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states=states, published_retention_seconds=14 * _DAY
    )
    assert report.targets == []


def test_stale_published_media_is_purged_and_fresh_is_kept(tmp_path: Path) -> None:
    _published(tmp_path, "old.mp4", age_days=20)
    _published(tmp_path, "recent.mp4", age_days=3)
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states={}, published_retention_seconds=14 * _DAY
    )
    reasons = _reasons(report)
    assert reasons == {"old.mp4": "stale_published"}


def test_staging_dir_and_hidden_files_are_not_treated_as_published(tmp_path: Path) -> None:
    # An active .part keeps .staging non-empty; the directory itself and any
    # hidden control file must never be swept as published media.
    _staged(tmp_path, "ingu_live")
    (tmp_path / ".keep").write_bytes(b"")
    os.utime(tmp_path / ".keep", (_NOW - 99 * _DAY, _NOW - 99 * _DAY))
    states = {"ingu_live": (STATUS_PENDING, _NOW + 3600)}
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states=states, published_retention_seconds=14 * _DAY
    )
    assert report.targets == []


def test_report_totals_and_metadata(tmp_path: Path) -> None:
    _published(tmp_path, "old.mp4", age_days=30, body=b"0123456789")
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states={}, published_retention_seconds=14 * _DAY
    )
    (target,) = report.targets
    assert target.size_bytes == 10
    assert target.age_seconds == 30 * _DAY
    assert report.total_bytes == 10


def test_apply_gc_deletes_targets_and_tolerates_missing(tmp_path: Path) -> None:
    p = _published(tmp_path, "old.mp4", age_days=20)
    report = collect_gc_targets(
        str(tmp_path), now_unix=_NOW, token_states={}, published_retention_seconds=14 * _DAY
    )
    removed = apply_gc(report)
    assert [os.path.basename(t.path) for t in removed] == ["old.mp4"]
    assert not p.exists()
    # Idempotent: applying again over already-deleted targets removes nothing.
    assert apply_gc(report) == []


def test_missing_ingest_dir_yields_no_targets(tmp_path: Path) -> None:
    report = collect_gc_targets(
        str(tmp_path / "does-not-exist"), now_unix=_NOW, token_states={},
        published_retention_seconds=14 * _DAY,
    )
    assert report.targets == []
