"""Master-key lifecycle for SqliteFernetTokenStore (ADR D2).

The key lives at ``~/.config/tubekit/master.key`` with mode ``0600``. It is
NEVER stored in the repo, NEVER in ``.env``, NEVER in systemd ``Environment=``
directives. Failure to load is a hard startup error with a remediation hint.
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


class MasterKeyMissingError(RuntimeError):
    """Raised at startup when the master key cannot be found. Carries remediation."""


def _resolve(path: Path) -> Path:
    return Path(os.path.expanduser(str(path)))


def generate_master_key(path: Path) -> None:
    """Create a fresh Fernet master key at ``path`` with mode 0600.

    Refuses to overwrite an existing key (rotation is a distinct operation —
    see :func:`tubekit.oauth.sqlite_fernet.rotate_master_key`).
    """
    target = _resolve(path)
    if target.exists():
        raise FileExistsError(f"master key already exists at {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    # Create with restrictive perms from the outset (no race window at 0644).
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    os.chmod(target, 0o600)


def load_master_key(path: Path) -> Fernet:
    """Load the master key and return a :class:`Fernet`. Hard error if absent."""
    target = _resolve(path)
    if not target.exists():
        raise MasterKeyMissingError(
            f"master key not found at {path}\nrun: tubekit auth init-master-key"
        )
    return Fernet(target.read_bytes())
