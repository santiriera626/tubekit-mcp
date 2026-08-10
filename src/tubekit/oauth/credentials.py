"""Build refreshed Google credentials from a StoredCredential (Plan 00 Seam 11).

A refresh failure is translated to :class:`ChannelOAuthExpired` (fingerprints
only), the single exception the services map to ``OAUTH_CHANNEL_EXPIRED``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tubekit.clock import now_unix
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.oauth.store import StoredCredential

# RFC 6749 §5.2 token-endpoint error codes — the ONLY values we ever persist for an
# OAuth refresh failure. The raw exception (a google RefreshError) can echo the
# token-endpoint response body, which may contain the refresh token; normalizing to a
# fixed slug means that text can never reach the immutable, hash-chained audit log even
# if a caller later wires `oauth_token_expired_detected` (audit finding #17).
_OAUTH_ERROR_CODES = (
    "invalid_request",
    "invalid_client",
    "invalid_grant",
    "unauthorized_client",
    "unsupported_grant_type",
    "invalid_scope",
)
_GENERIC_REFRESH_ERROR = "refresh_failed"


def _normalize_refresh_error(exc: Exception) -> str:
    """Collapse a refresh exception to a fixed, secret-free taxonomy slug."""
    text = str(exc).lower()
    for code in _OAUTH_ERROR_CODES:
        if re.search(rf"\b{code}\b", text):
            return code
    return _GENERIC_REFRESH_ERROR


def load_client_secret(path: str | Path) -> tuple[str, str]:
    """Read a Google ``client_secret.json`` and return ``(client_id, client_secret)``.

    Uses the same ``installed``-or-``web`` accessor as ``oauth/bootstrap.py``.
    A confidential (Desktop/Web) client needs these at *refresh* time, not only
    at bootstrap — google-auth rejects a refresh without them client-side.
    """
    cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    app = cfg.get("installed") or cfg.get("web")
    if not app:
        raise RuntimeError(
            "client_secret.json must contain an 'installed' or 'web' client"
        )
    return app["client_id"], app["client_secret"]


def _default_refresh(
    *,
    refresh_token: str,
    scopes: list[str],
    client_id: str | None = None,
    client_secret: str | None = None,
) -> Any:
    """Mint a fresh access token via google-auth. Imported lazily for tests.

    ``client_id``/``client_secret`` are required for a confidential client; a
    refresh without them fails client-side before any network call.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = Credentials(  # type: ignore[no-untyped-call]
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=scopes,
        client_id=client_id,
        client_secret=client_secret,
    )
    creds.refresh(Request())  # type: ignore[no-untyped-call]
    return creds


def build_credentials(
    stored: StoredCredential,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    refresh: Callable[..., Any] = _default_refresh,
) -> Any:
    """Return refreshed Google credentials, or raise :class:`ChannelOAuthExpired`.

    ``client_id``/``client_secret`` are forwarded to the refresh callable: a
    confidential client cannot refresh without them (same requirement the
    upstream clients satisfy via ``_default_build_service``).
    """
    try:
        return refresh(
            refresh_token=stored.refresh_token,
            scopes=stored.scopes,
            client_id=client_id,
            client_secret=client_secret,
        )
    except Exception as exc:  # any refresh failure is a channel-expiry signal
        # Never store str(exc): it can echo the token-endpoint body (audit #17).
        raise ChannelOAuthExpired(
            channel_alias=stored.channel_alias,
            token_fp=stored.token_fp,
            last_refresh_attempt_at=now_unix(),
            upstream_error_message=_normalize_refresh_error(exc),
        ) from exc
