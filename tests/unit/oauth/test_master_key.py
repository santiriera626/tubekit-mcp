from __future__ import annotations

import stat
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from tubekit.oauth.master_key import (
    MasterKeyMissingError,
    generate_master_key,
    load_master_key,
)


def test_generate_writes_0600_key(tmp_path: Path) -> None:
    key_path = tmp_path / "master.key"
    generate_master_key(key_path)
    assert key_path.exists()
    mode = stat.S_IMODE(key_path.stat().st_mode)
    assert mode == 0o600
    # The bytes are a valid Fernet key (round-trips):
    f = Fernet(key_path.read_bytes())
    assert f.decrypt(f.encrypt(b"x")) == b"x"


def test_generate_refuses_to_overwrite(tmp_path: Path) -> None:
    key_path = tmp_path / "master.key"
    generate_master_key(key_path)
    with pytest.raises(FileExistsError):
        generate_master_key(key_path)


def test_load_missing_raises_with_remediation_hint(tmp_path: Path) -> None:
    missing = tmp_path / "nope" / "master.key"
    with pytest.raises(MasterKeyMissingError) as exc:
        load_master_key(missing)
    msg = str(exc.value)
    assert "master key not found" in msg
    assert "tubekit auth init-master-key" in msg


def test_load_returns_fernet(tmp_path: Path) -> None:
    key_path = tmp_path / "master.key"
    generate_master_key(key_path)
    fernet = load_master_key(key_path)
    token = fernet.encrypt(b"refresh")
    assert fernet.decrypt(token) == b"refresh"


def test_expanduser_is_applied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    generate_master_key(Path("~/master.key"))
    assert (tmp_path / "master.key").exists()
    load_master_key(Path("~/master.key"))
