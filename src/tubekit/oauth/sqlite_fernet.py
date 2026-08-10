"""Default TokenStore: Fernet-encrypted refresh tokens in SQLite (ADR D2).

Refresh tokens are encrypted at rest with the master key. The DB stores the
ciphertext plus the 8-char fingerprint for audit correlation — never the
plaintext. Master-key rotation re-encrypts every row in a single transaction.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import EventType, oauth_master_key_rotated
from tubekit.audit.log import append_event
from tubekit.clock import now_unix
from tubekit.db import transaction
from tubekit.oauth.errors import CredentialUndecryptable
from tubekit.oauth.store import StoredCredential, fingerprint


class SqliteFernetTokenStore:
    """Refresh-token store using Fernet symmetric encryption over SQLite."""

    def __init__(self, engine: Engine, fernet: Fernet) -> None:
        self._engine = engine
        self._fernet = fernet

    def get(self, channel_alias: str) -> StoredCredential | None:
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT channel_id, gcp_project_id, encrypted_refresh_token, scopes
                    FROM oauth_credentials
                    WHERE channel_alias = :a AND revoked_at IS NULL
                    """
                ),
                {"a": channel_alias},
            ).one_or_none()
        if row is None:
            return None
        try:
            refresh_token = self._fernet.decrypt(bytes(row[2])).decode("utf-8")
        except InvalidToken as exc:
            # Raw InvalidToken would escape unmapped as a -32603 with a crypto
            # traceback on every metered request. Name the real condition.
            raise CredentialUndecryptable(channel_alias=channel_alias) from exc
        return StoredCredential(
            channel_alias=channel_alias,
            channel_id=row[0],
            gcp_project_id=row[1],
            refresh_token=refresh_token,
            token_fp=fingerprint(refresh_token),
            scopes=json.loads(row[3]),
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
        now = now_unix()
        token_fp = fingerprint(refresh_token)
        cipher = self._fernet.encrypt(refresh_token.encode("utf-8"))
        with transaction(self._engine) as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO oauth_credentials
                        (channel_alias, channel_id, gcp_project_id,
                         encrypted_refresh_token, encrypted_token_fp, scopes,
                         created_at, updated_at, revoked_at)
                    VALUES (:a, :cid, :p, :ct, :fp, :sc, :now, :now, NULL)
                    ON CONFLICT(channel_alias) DO UPDATE SET
                        channel_id = excluded.channel_id,
                        gcp_project_id = excluded.gcp_project_id,
                        encrypted_refresh_token = excluded.encrypted_refresh_token,
                        encrypted_token_fp = excluded.encrypted_token_fp,
                        scopes = excluded.scopes,
                        updated_at = excluded.updated_at,
                        revoked_at = NULL
                    """
                ),
                {
                    "a": channel_alias,
                    "cid": channel_id,
                    "p": gcp_project_id,
                    "ct": cipher,
                    "fp": token_fp,
                    "sc": json.dumps(scopes),
                    "now": now,
                },
            )
        return token_fp

    def rotate(self, channel_alias: str, *, new_refresh_token: str) -> tuple[str, str]:
        existing = self.get(channel_alias)
        if existing is None:
            raise KeyError(channel_alias)
        old_fp = existing.token_fp
        new_fp = fingerprint(new_refresh_token)
        cipher = self._fernet.encrypt(new_refresh_token.encode("utf-8"))
        now = now_unix()
        with transaction(self._engine) as conn:
            conn.execute(
                text(
                    """
                    UPDATE oauth_credentials
                    SET encrypted_refresh_token = :ct,
                        encrypted_token_fp = :fp,
                        updated_at = :now
                    WHERE channel_alias = :a AND revoked_at IS NULL
                    """
                ),
                {"ct": cipher, "fp": new_fp, "now": now, "a": channel_alias},
            )
        # Persist of Google-rotated token is paired with an audit event,
        # carrying fingerprints only (ADR D2 non-negotiable 4, D3 no-secrets).
        append_event(
            self._engine,
            event_type=EventType.OAUTH_TOKEN_REFRESHED,
            channel_alias=channel_alias,
            channel_id=existing.channel_id,
            actor_type="system",
            actor_id="local",
            payload={"old_token_fp": old_fp, "new_token_fp": new_fp},
        )
        return old_fp, new_fp

    def revoke(self, channel_alias: str) -> None:
        now = now_unix()
        with transaction(self._engine) as conn:
            conn.execute(
                text(
                    """
                    UPDATE oauth_credentials
                    SET revoked_at = :now, updated_at = :now
                    WHERE channel_alias = :a AND revoked_at IS NULL
                    """
                ),
                {"now": now, "a": channel_alias},
            )

    # --- read accessors (Seam 10) ---
    def get_refresh_token(self, channel_alias: str) -> str | None:
        cred = self.get(channel_alias)
        return cred.refresh_token if cred is not None else None

    def fingerprint(self, channel_alias: str) -> str | None:
        """Per-channel fingerprint read from the stored ``encrypted_token_fp``
        column (no decrypt needed). Distinct from the module-level
        :func:`tubekit.oauth.store.fingerprint(refresh_token)` helper."""
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT encrypted_token_fp FROM oauth_credentials "
                    "WHERE channel_alias = :a AND revoked_at IS NULL"
                ),
                {"a": channel_alias},
            ).one_or_none()
        return None if row is None else str(row[0])



class RotationAuditIncomplete(RuntimeError):
    """The re-encrypt committed and ``on_committed`` ran, but some audit rows failed.

    State is CONSISTENT — the table and the promoted key material match. The caller
    must surface "do not roll back the key"; the only thing missing is part of the
    ``oauth.master_key_rotated`` attestation trail.
    """

    def __init__(self, *, rotated: int, appended: int) -> None:
        self.rotated = rotated
        self.appended = appended
        super().__init__(
            f"rotation committed; only {appended}/{rotated} audit row(s) appended"
        )


def rotate_master_key(
    engine: Engine,
    *,
    old_fernet: Fernet,
    new_fernet: Fernet,
    on_committed: Callable[[], None] | None = None,
) -> int:
    """Re-encrypt every credential row from ``old_fernet`` to ``new_fernet``.

    Runs inside a single ``BEGIN IMMEDIATE`` transaction (ADR D2 non-negotiable
    2): if any row fails, the whole rotation rolls back and the DB is unchanged.
    Returns the number of rows re-encrypted.

    Emits one ``oauth.master_key_rotated`` row per credential (audit #1). This is
    the most sensitive operation there is over the credential store — the runbook
    prescribes it for suspected key compromise and for offboarding anyone with
    filesystem access to master.key — and it used to leave no trace whatsoever:
    an insider could read the key, exfiltrate every refresh token, re-encrypt the
    table under material they control, and the sealed chain would stay silent,
    indistinguishable from "never rotated". A legitimate rotation was equally
    unprovable, so nobody could show WHEN a compromise window was closed.

    The rows are appended AFTER the transaction commits, for two reasons:
    ``append_event`` opens its own write transaction and would deadlock against
    the ``BEGIN IMMEDIATE`` lock still held here, and a rotation that rolls back
    must not leave rows attesting one that never happened.

    ``on_committed`` runs immediately after the commit and BEFORE the audit
    rows: the commit is the point of no return, so the caller's key promotion
    must not sit behind N further write transactions, any of which can fail
    (e.g. the writer lock past busy_timeout with the server still up). An audit
    failure after that point raises :class:`RotationAuditIncomplete` — state is
    consistent, only the attestation trail is short.
    """
    with transaction(engine) as conn:
        rows = conn.execute(
            text(
                "SELECT channel_alias, channel_id, encrypted_refresh_token, "
                "encrypted_token_fp FROM oauth_credentials"
            )
        ).all()
        rotated: list[tuple[str, str, str]] = []
        for alias, channel_id, cipher, token_fp in rows:
            plaintext = old_fernet.decrypt(bytes(cipher))
            recipher = new_fernet.encrypt(plaintext)
            conn.execute(
                text(
                    "UPDATE oauth_credentials SET encrypted_refresh_token = :ct "
                    "WHERE channel_alias = :a"
                ),
                {"ct": recipher, "a": alias},
            )
            rotated.append((str(alias), str(channel_id), str(token_fp)))

    count = len(rotated)
    if on_committed is not None:
        on_committed()
    appended = 0
    try:
        for alias, channel_id, token_fp in rotated:
            event_type, payload = oauth_master_key_rotated(
                token_fp=token_fp, rows_rotated=count
            )
            # channel_id is carried explicitly: append_event binds BOTH alias and id
            # into the row_hash, so passing None would drop the very attribution the
            # chain guarantees.
            append_event(
                engine,
                event_type=event_type,
                channel_alias=alias,
                channel_id=channel_id,
                actor_type="system",
                actor_id="local",
                payload=payload,
            )
            appended += 1
    except Exception as exc:
        raise RotationAuditIncomplete(rotated=count, appended=appended) from exc
    return count
