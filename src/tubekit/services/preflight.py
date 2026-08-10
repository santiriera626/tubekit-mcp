"""run_check_oauth — zero-quota OAuth liveness pre-flight (ADR D9 health family).

A read-only probe the consuming agent runs BEFORE a quota-spending call to learn
whether a channel's stored OAuth grant still refreshes. It hits only Google's
OAuth token endpoint (via ``deps.credentials_for``) — never the Data API — so it
charges ZERO quota.

A revoked/expired grant is reported as ``oauth_ok=False`` (a successful probe
with a negative result), not raised as a tool failure; only an unknown channel
alias is a ``validation_error``. Carries fingerprints only — never the refresh
token. This is also the honest source of ``valid_until_unix``: the persisted
store returns ``None`` (refresh grants are unbounded), but a live refresh yields
the *access* token's expiry, which is the number a caller actually wants.

The envelope also echoes the resolved ``channel_id`` (from the registry, present
even when no grant is stored) so a consumer can assert — at zero quota — that an
alias is bound to the brand it expects, the channel-ownership check the brokered
e2e could otherwise only confirm by eye in Studio.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from tubekit.models.envelope import ToolResult, ToolResultSuccess
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.oauth.store import fingerprint
from tubekit.services._common import resolve_channel
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error


def _expiry_unix(creds: Any) -> int | None:
    """Access-token expiry as unix seconds. google-auth sets ``.expiry`` to a
    naive UTC datetime after a refresh; a missing/None expiry means unknown."""
    expiry = getattr(creds, "expiry", None)
    if expiry is None:
        return None
    return int(expiry.replace(tzinfo=UTC).timestamp())


def run_check_oauth(
    *,
    deps: ServiceDeps,
    channel: str,
    actor: tuple[str, str],
) -> ToolResult:
    """Probe one channel's OAuth grant. Read-only, no audit event, zero quota."""
    try:
        cfg = resolve_channel(deps, channel)
    except ValidationError as exc:
        return to_tool_error(exc)

    credential = deps.token_store.get(cfg.alias)
    if credential is None:
        return ToolResultSuccess(
            data={
                "channel": cfg.alias,
                "channel_id": cfg.channel_id,
                "oauth_ok": False,
                "reason": "no_stored_credential",
                "valid_until_unix": None,
                "token_fp": None,
            }
        )

    token_fp = fingerprint(credential.refresh_token)
    try:
        creds = deps.credentials_for(cfg.alias)
    except ChannelOAuthExpired:
        return ToolResultSuccess(
            data={
                "channel": cfg.alias,
                "channel_id": cfg.channel_id,
                "oauth_ok": False,
                "reason": "refresh_rejected",
                "valid_until_unix": None,
                "token_fp": token_fp,
            }
        )

    return ToolResultSuccess(
        data={
            "channel": cfg.alias,
            "channel_id": cfg.channel_id,
            "oauth_ok": True,
            "valid_until_unix": _expiry_unix(creds),
            "token_fp": token_fp,
        }
    )
