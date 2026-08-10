"""TokenStore Protocol and shared credential record (ADR D2).

The store is the only component that ever sees a plaintext refresh token.
Everything else in the codebase works with the 8-char fingerprint
(`sha256(refresh_token)[:8]`) — never the secret.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


def fingerprint(refresh_token: str) -> str:
    """Return ``sha256(refresh_token)[:8]`` — the only token shadow we persist or log."""
    return hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class StoredCredential:
    """A decrypted credential as returned by :meth:`TokenStore.get`.

    ``refresh_token`` is plaintext — callers must never log, audit, or emit it.
    ``token_fp`` is the safe shadow for telemetry/audit.
    """

    channel_alias: str
    channel_id: str
    gcp_project_id: str
    refresh_token: str
    token_fp: str
    scopes: list[str]


@runtime_checkable
class TokenStore(Protocol):
    """Abstract refresh-token store (ADR D2, Plan 00 Seam 10 — superset).

    Two backends ship: SqliteFernet (default) and InMemory (tests). OracleVault
    is a defined-but-deferred v1.1 backend (ADR §8) — selecting it raises
    ``NotImplementedError``. Selected at boot by ``settings.token_backend`` via
    :func:`tubekit.oauth.build_token_store`. The Protocol is the superset of the
    write side (`get`/`put`/`rotate`/`revoke`) and the read accessors Plan 05's
    server/healthz needs (`get_refresh_token`/`fingerprint`).
    """

    # --- write side ---
    def get(self, channel_alias: str) -> StoredCredential | None:
        """Return the active (non-revoked) credential for ``channel_alias`` or ``None``."""
        ...

    def put(
        self,
        *,
        channel_alias: str,
        channel_id: str,
        gcp_project_id: str,
        refresh_token: str,
        scopes: list[str],
    ) -> str:
        """Insert or replace a credential. Returns the new ``token_fp``."""
        ...

    def rotate(self, channel_alias: str, *, new_refresh_token: str) -> tuple[str, str]:
        """Replace the stored refresh token. Returns ``(old_fp, new_fp)``.

        Raises ``KeyError`` if the channel has no active credential.
        """
        ...

    def revoke(self, channel_alias: str) -> None:
        """Mark the credential revoked. Subsequent ``get`` returns ``None``."""
        ...

    # --- read accessors (Plan 05 server.build_app / health_payload) ---
    def get_refresh_token(self, channel_alias: str) -> str | None:
        """Plaintext refresh token, or ``None`` if absent/revoked. Convenience over ``get``."""
        ...

    def fingerprint(self, channel_alias: str) -> str | None:
        """``sha256(refresh_token)[:8]`` for the channel, or ``None``. (Distinct from
        the module-level :func:`fingerprint(refresh_token)` helper above.)"""
        ...

