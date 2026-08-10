from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from tubekit.process import PRIVATE_FILE_UMASK, harden_file_creation_mask


@pytest.fixture(autouse=True)
def _restore_umask() -> object:
    previous = os.umask(0o022)
    os.umask(previous)
    yield
    os.umask(previous)


def test_harden_file_creation_mask_returns_the_previous_mask() -> None:
    os.umask(0o022)
    assert harden_file_creation_mask() == 0o022


def test_files_created_afterwards_are_not_readable_by_group_or_other(tmp_path: Path) -> None:
    """The failure this guards: `state.db` landing 0644 next to `master.key`.

    SQLite, the WAL/SHM sidecars and the audit exports are all created by the
    process with mode 0666 masked by the umask, so a default 0022 leaves the
    hash-chained audit log and the encrypted OAuth blobs readable by every
    other account in the container's group. Only the 0750 parent directory
    stood between them and any such reader.
    """
    os.umask(0o022)
    harden_file_creation_mask()

    created = tmp_path / "state.db"
    fd = os.open(created, os.O_CREAT | os.O_WRONLY, 0o666)
    os.close(fd)

    mode = stat.S_IMODE(created.stat().st_mode)
    assert mode == 0o600, oct(mode)


def test_directories_created_afterwards_are_private(tmp_path: Path) -> None:
    os.umask(0o022)
    harden_file_creation_mask()

    created = tmp_path / "segments"
    created.mkdir()

    mode = stat.S_IMODE(created.stat().st_mode)
    assert mode == 0o700, oct(mode)


def test_mask_value_is_owner_only() -> None:
    assert PRIVATE_FILE_UMASK == 0o077
