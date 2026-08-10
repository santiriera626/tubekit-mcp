from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from tubekit.config import Settings
from tubekit.db import make_engine
from tubekit.oauth import build_token_store
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.oauth.master_key import generate_master_key
from tubekit.oauth.sqlite_fernet import SqliteFernetTokenStore
from tubekit.oauth.store import TokenStore


def test_in_memory_backend_selected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    store = build_token_store(Settings(), engine=object())  # type: ignore[arg-type]
    assert isinstance(store, InMemoryTokenStore)
    assert isinstance(store, TokenStore)


def test_sqlite_fernet_backend_selected(
    migrate_db: Callable[[str | Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "state.db"
    key_path = tmp_path / "master.key"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    monkeypatch.setenv("TUBEKIT_MASTER_KEY_PATH", str(key_path))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "sqlite_fernet")
    migrate_db(db_path)
    generate_master_key(key_path)
    settings = Settings()
    store = build_token_store(settings, engine=make_engine(str(db_path)))
    assert isinstance(store, SqliteFernetTokenStore)
    assert isinstance(store, TokenStore)


def test_oracle_vault_backend_raises_not_implemented(monkeypatch: pytest.MonkeyPatch) -> None:
    """OracleVault is a documented-but-deferred backend (ADR D2/§8). Selecting it
    must fail with a clear NotImplementedError, not a ModuleNotFoundError from a
    lazy import of a file that does not ship. Regression for audit finding #24."""
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "oracle_vault")
    with pytest.raises(NotImplementedError, match="oracle_vault"):
        build_token_store(Settings(), engine=object())  # type: ignore[arg-type]
