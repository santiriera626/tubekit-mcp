"""Process-wide file-creation policy.

Everything this server persists is sensitive: `state.db` holds the hash-chained
audit log and the Fernet-encrypted OAuth refresh tokens, its `-wal`/`-shm`
sidecars hold the same rows before a checkpoint, and `audit export`/`audit seal`
write plaintext segments of the chain. SQLite and the export writers all create
with mode 0666, so the process umask is what actually decides who can read them.

The deployed default was 0022, which produced 0644 files sitting beside a 0600
`master.key` — only the 0750 parent directory kept them from other accounts,
and a single permissive `mkdir` anywhere upstream would have undone that. Each
entry point therefore narrows the mask before it opens anything.
"""

from __future__ import annotations

import os

PRIVATE_FILE_UMASK = 0o077
"""Mask that clears every group and other permission bit (files 0600, dirs 0700)."""


def harden_file_creation_mask() -> int:
    """Restrict this process to owner-only file creation; return the old mask.

    Call once, early, from an entry point — `os.umask` is process-wide and not
    thread-safe, so it must not be toggled while requests are in flight.
    """
    return os.umask(PRIVATE_FILE_UMASK)
