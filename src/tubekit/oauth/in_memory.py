"""In-memory TokenStore for tests (ADR D2). NEVER selected in production."""

from __future__ import annotations

from dataclasses import dataclass

from tubekit.oauth.store import StoredCredential, fingerprint


@dataclass
class _Entry:
    channel_id: str
    gcp_project_id: str
    refresh_token: str
    scopes: list[str]
    revoked: bool = False


class InMemoryTokenStore:
    """Volatile TokenStore backed by a dict. For unit/integration tests only."""

    def __init__(self) -> None:
        self._entries: dict[str, _Entry] = {}

    def get(self, channel_alias: str) -> StoredCredential | None:
        entry = self._entries.get(channel_alias)
        if entry is None or entry.revoked:
            return None
        return StoredCredential(
            channel_alias=channel_alias,
            channel_id=entry.channel_id,
            gcp_project_id=entry.gcp_project_id,
            refresh_token=entry.refresh_token,
            token_fp=fingerprint(entry.refresh_token),
            scopes=list(entry.scopes),
        )

    def put(
        self,
        *,
        channel_alias: str,
        channel_id: str,
        gcp_project_id: str,
        refresh_token: str,
        scopes: list[str],
    ) -> str:
        self._entries[channel_alias] = _Entry(
            channel_id=channel_id,
            gcp_project_id=gcp_project_id,
            refresh_token=refresh_token,
            scopes=list(scopes),
        )
        return fingerprint(refresh_token)

    def rotate(self, channel_alias: str, *, new_refresh_token: str) -> tuple[str, str]:
        entry = self._entries.get(channel_alias)
        if entry is None or entry.revoked:
            raise KeyError(channel_alias)
        old_fp = fingerprint(entry.refresh_token)
        entry.refresh_token = new_refresh_token
        return old_fp, fingerprint(new_refresh_token)

    def revoke(self, channel_alias: str) -> None:
        entry = self._entries.get(channel_alias)
        if entry is not None:
            entry.revoked = True

    # --- read accessors (Seam 10) ---
    def get_refresh_token(self, channel_alias: str) -> str | None:
        cred = self.get(channel_alias)
        return cred.refresh_token if cred is not None else None

    def fingerprint(self, channel_alias: str) -> str | None:
        cred = self.get(channel_alias)
        return cred.token_fp if cred is not None else None

