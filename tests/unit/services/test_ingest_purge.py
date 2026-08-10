"""purge_ingest_file: close the ingest staging lifecycle after a confirmed upload.

The brokered-ingest drop zone is *staging*, not an archive — YouTube holds the
canonical copy once the insert returns a video_id. Age-based GC alone let 12 GB
masters sit for the full retention window and filled the VPS disk,
so a confirmed upload purges its own source file.

The containment rules are the security surface: `video_path` is client-supplied,
so the purge MUST refuse anything that does not resolve inside the configured
ingest directory (symlink escapes included) and MUST never touch `.staging/`
(the ledger owns those — a live resumable upload keeps its `.part`).
"""

from __future__ import annotations

import os
from pathlib import Path

from tubekit.services._media import (
    PURGE_ALREADY_GONE,
    PURGE_DISABLED,
    PURGE_NO_INGEST_DIR,
    PURGE_NOT_A_REGULAR_FILE,
    PURGE_OUTSIDE_INGEST_DIR,
    PURGE_STAGING_FILE,
    PURGED,
    purge_ingest_file,
)


def test_purges_a_file_inside_the_ingest_dir(tmp_path: Path) -> None:
    media = tmp_path / "master.mp4"
    media.write_bytes(b"0123456789")

    outcome = purge_ingest_file(str(tmp_path), str(media))

    assert outcome.purged is True
    assert outcome.reason == PURGED
    assert outcome.freed_bytes == 10
    assert not media.exists()


def test_refuses_a_path_outside_the_ingest_dir(tmp_path: Path) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    outsider = tmp_path / "elsewhere.mp4"
    outsider.write_bytes(b"keep me")

    outcome = purge_ingest_file(str(ingest), str(outsider))

    assert outcome.purged is False
    assert outcome.reason == PURGE_OUTSIDE_INGEST_DIR
    assert outsider.exists(), "a path outside the ingest dir must never be deleted"


def test_refuses_a_traversal_path_that_escapes_the_ingest_dir(tmp_path: Path) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    victim = tmp_path / "secret.key"
    victim.write_bytes(b"secret")

    outcome = purge_ingest_file(str(ingest), str(ingest / ".." / "secret.key"))

    assert outcome.purged is False
    assert outcome.reason == PURGE_OUTSIDE_INGEST_DIR
    assert victim.exists()


def test_refuses_a_symlink_escaping_the_ingest_dir(tmp_path: Path) -> None:
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    victim = tmp_path / "secret.key"
    victim.write_bytes(b"secret")
    link = ingest / "innocent.mp4"
    link.symlink_to(victim)

    outcome = purge_ingest_file(str(ingest), str(link))

    assert outcome.purged is False
    assert outcome.reason == PURGE_OUTSIDE_INGEST_DIR
    assert victim.exists(), "a symlink must not become a delete primitive"


def test_refuses_a_prefix_sibling_of_the_ingest_dir(tmp_path: Path) -> None:
    # /opt/tubekit-ingest-old must not be treated as inside /opt/tubekit-ingest:
    # containment is per path component, not a string prefix.
    ingest = tmp_path / "ingest"
    ingest.mkdir()
    sibling = tmp_path / "ingest-old"
    sibling.mkdir()
    victim = sibling / "master.mp4"
    victim.write_bytes(b"keep me")

    outcome = purge_ingest_file(str(ingest), str(victim))

    assert outcome.purged is False
    assert outcome.reason == PURGE_OUTSIDE_INGEST_DIR
    assert victim.exists()


def test_refuses_the_ingest_dir_itself(tmp_path: Path) -> None:
    # Containment is strict, so the root fails that gate before the file-type
    # gate is ever reached — the safest of the two rejections.
    outcome = purge_ingest_file(str(tmp_path), str(tmp_path))

    assert outcome.purged is False
    assert outcome.reason == PURGE_OUTSIDE_INGEST_DIR
    assert tmp_path.exists()


def test_refuses_a_directory_inside_the_ingest_dir(tmp_path: Path) -> None:
    nested = tmp_path / "batch"
    nested.mkdir()

    outcome = purge_ingest_file(str(tmp_path), str(nested))

    assert outcome.purged is False
    assert outcome.reason == PURGE_NOT_A_REGULAR_FILE
    assert nested.exists()


def test_refuses_a_staging_part_file(tmp_path: Path) -> None:
    # .staging is the ledger's territory: a pending, unexpired token's .part is a
    # live resumable upload. Only `tubekit ingest gc` may reclaim those.
    staging = tmp_path / ".staging"
    staging.mkdir()
    part = staging / "ingu_abc.part"
    part.write_bytes(b"partial")

    outcome = purge_ingest_file(str(tmp_path), str(part))

    assert outcome.purged is False
    assert outcome.reason == PURGE_STAGING_FILE
    assert part.exists()


def test_no_ingest_dir_configured_is_a_no_op(tmp_path: Path) -> None:
    media = tmp_path / "master.mp4"
    media.write_bytes(b"bytes")

    outcome = purge_ingest_file(None, str(media))

    assert outcome.purged is False
    assert outcome.reason == PURGE_NO_INGEST_DIR
    assert media.exists(), "without an ingest mount the server owns no staging to purge"


def test_disabled_is_a_no_op(tmp_path: Path) -> None:
    media = tmp_path / "master.mp4"
    media.write_bytes(b"bytes")

    outcome = purge_ingest_file(str(tmp_path), str(media), enabled=False)

    assert outcome.purged is False
    assert outcome.reason == PURGE_DISABLED
    assert media.exists()


def test_already_gone_is_idempotent(tmp_path: Path) -> None:
    outcome = purge_ingest_file(str(tmp_path), str(tmp_path / "vanished.mp4"))

    assert outcome.purged is False
    assert outcome.reason == PURGE_ALREADY_GONE
    assert outcome.freed_bytes == 0


def test_undeletable_file_reports_failure_without_raising(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """An OS-level delete failure is reported, never raised — the upload has
    already succeeded by then.

    The failure is injected rather than provoked with a read-only parent: CI runs
    the suite as root, and root ignores directory permission bits, so a `chmod`
    based version of this test passes locally and silently deletes the file under
    CI.
    """
    media = tmp_path / "master.mp4"
    media.write_bytes(b"bytes")

    def _eacces(_path: str) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(os, "remove", _eacces)

    outcome = purge_ingest_file(str(tmp_path), str(media))

    assert outcome.purged is False
    assert outcome.reason.startswith("failed:")
    assert media.exists()


# --- The audit write must not resurrect the exception the purge just swallowed ---


def test_purge_survives_a_failing_audit_write(  # type: ignore[no-untyped-def]
    make_deps, channel, tmp_path, monkeypatch
) -> None:
    """`purge_ingest_source` promises never to raise, because by the time it runs
    the video is already on YouTube and the result is durably stored. Swallowing
    the OS error but letting the *audit* insert propagate would break that promise
    in the worst way: the file is already gone, so the client's retry cannot even
    replay — sha256_file runs before the idempotency lookup and fails on ENOENT.
    """
    from tubekit.services import _common

    ingest = tmp_path / "ingest"
    ingest.mkdir()
    media = ingest / "master.mp4"
    media.write_bytes(b"bytes")

    def _boom(engine, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("database is locked")

    monkeypatch.setattr(_common, "append_event", _boom)
    deps = make_deps(ingest_dir=str(ingest))

    purged = _common.purge_ingest_source(
        deps, channel, path=str(media), tool="upload_video", actor=("stdio", "local")
    )

    assert purged is True
    assert not media.exists()
