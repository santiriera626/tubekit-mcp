"""Brokered-ingest disk reclaimer.

The PUT endpoint stages uploads under ``<ingest_dir>/.staging/<token_id>.part``
and publishes the verified file to ``<ingest_dir>/<filename>`` (where
``upload_video`` reads it). Neither path is ever cleaned up: orphan ``.part``
files from tokens that were never resumed, and published media long since
consumed, accumulate on the VPS without bound. This module computes — and, on
request, applies — a garbage-collection plan over two retention clocks:

* **staged ``.part``** — purge once the token is no longer resumable: unknown to
  the ledger, expired, or already completed. A still-pending, not-yet-expired
  token keeps its ``.part`` (a live resumable upload).
* **published media** — purge once older than the retention window (the brokered
  upload, or an rsync-dropped file, that nothing touched for N days).

``collect_gc_targets`` is pure (filesystem + injected token states in, plan out)
so it unit-tests without a DB; ``apply_gc`` performs the deletions.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from tubekit.ingest.ledger import STATUS_PENDING

_STAGING_DIRNAME = ".staging"
_PART_SUFFIX = ".part"

REASON_ORPHAN_PART = "orphan_part"
REASON_STALE_PUBLISHED = "stale_published"


@dataclass(frozen=True)
class GcTarget:
    path: str
    reason: str  # REASON_ORPHAN_PART | REASON_STALE_PUBLISHED
    size_bytes: int
    age_seconds: int


@dataclass(frozen=True)
class GcReport:
    targets: list[GcTarget]

    @property
    def total_bytes(self) -> int:
        return sum(t.size_bytes for t in self.targets)


def _target_for(path: str, reason: str, now_unix: int) -> GcTarget:
    st = os.stat(path)
    return GcTarget(
        path=path,
        reason=reason,
        size_bytes=st.st_size,
        age_seconds=max(0, now_unix - int(st.st_mtime)),
    )


def collect_gc_targets(
    ingest_dir: str,
    *,
    now_unix: int,
    token_states: dict[str, tuple[str, int]],
    published_retention_seconds: int,
) -> GcReport:
    """Plan the GC sweep. ``token_states`` maps ``token_id -> (status, expires_at)``
    for every ingest_uploads row (see ``ledger.token_states``)."""
    targets: list[GcTarget] = []

    # 1. Staged .part files: keep only those still resumable.
    staging = os.path.join(ingest_dir, _STAGING_DIRNAME)
    if os.path.isdir(staging):
        for name in sorted(os.listdir(staging)):
            if not name.endswith(_PART_SUFFIX):
                continue
            path = os.path.join(staging, name)
            if not os.path.isfile(path):
                continue
            token_id = name[: -len(_PART_SUFFIX)]
            state = token_states.get(token_id)
            resumable = (
                state is not None
                and state[0] == STATUS_PENDING
                and state[1] > now_unix
            )
            if not resumable:
                targets.append(_target_for(path, REASON_ORPHAN_PART, now_unix))

    # 2. Published media at the top level: purge once past the retention window.
    #    Hidden entries (incl. the .staging dir) are never swept here.
    if os.path.isdir(ingest_dir):
        for name in sorted(os.listdir(ingest_dir)):
            if name.startswith("."):
                continue
            path = os.path.join(ingest_dir, name)
            if not os.path.isfile(path):
                continue
            age = now_unix - int(os.stat(path).st_mtime)
            if age >= published_retention_seconds:
                targets.append(_target_for(path, REASON_STALE_PUBLISHED, now_unix))

    return GcReport(targets=targets)


def apply_gc(report: GcReport) -> list[GcTarget]:
    """Delete each planned target, skipping any that already vanished (a racing
    PUT/HEAD or a prior sweep). Returns the targets actually removed."""
    removed: list[GcTarget] = []
    for target in report.targets:
        try:
            os.remove(target.path)
        except FileNotFoundError:
            continue
        except OSError:
            continue
        removed.append(target)
    return removed
