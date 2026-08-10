"""tubekit.oauth — TokenStore backends and the build_token_store factory (Seam 10)."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.engine import Engine

from tubekit.config import Settings
from tubekit.oauth.store import TokenStore


def build_token_store(settings: Settings, engine: Engine) -> TokenStore:
    """Select the TokenStore backend from ``settings.token_backend``.

    Two backends ship today: ``sqlite_fernet`` (default) and ``in_memory``
    (tests). ``oracle_vault`` is a documented-but-deferred v1.1 backend (ADR
    D2/§8): the Protocol is defined, the implementation is not — selecting it
    raises ``NotImplementedError`` rather than failing late on a missing import.

    - ``sqlite_fernet`` (default): Fernet-encrypted refresh tokens in SQLite.
    - ``in_memory``: volatile dict backend (tests only).
    """
    backend = settings.token_backend
    if backend == "in_memory":
        from tubekit.oauth.in_memory import InMemoryTokenStore

        return InMemoryTokenStore()
    if backend == "sqlite_fernet":
        from tubekit.oauth.master_key import load_master_key
        from tubekit.oauth.sqlite_fernet import SqliteFernetTokenStore

        fernet = load_master_key(Path(settings.master_key_path))
        return SqliteFernetTokenStore(engine, fernet)
    if backend == "oracle_vault":
        raise NotImplementedError(
            "token_backend 'oracle_vault' is deferred to v1.1 (ADR D2/§8); "
            "the Protocol is defined but no implementation ships. Use 'sqlite_fernet'."
        )
    raise ValueError(f"unknown token_backend: {backend!r}")
