"""run_check_oauth: zero-quota OAuth liveness probe (the pre-flight a consuming
agent runs BEFORE a quota-spending call).

A live grant reports ``oauth_ok=True`` plus the access-token expiry; a revoked or
expired grant reports ``oauth_ok=False`` *without raising* — a down dependency is
a successful probe with a negative result, not a tool failure. Only a bad channel
alias is a ``validation_error``. The probe hits Google's OAuth token endpoint
only (via ``deps.credentials_for``) and never the Data API, so it charges zero
quota. Fingerprints only — never the refresh token.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.services import preflight


class _Creds:
    """Stand-in for the google-auth Credentials a refresh returns: only ``.expiry``
    (naive UTC datetime, as google-auth sets it) is read by the service."""

    def __init__(self, expiry: datetime | None) -> None:
        self.expiry = expiry


def test_check_oauth_live_grant_reports_expiry(make_deps, channel):  # type: ignore[no-untyped-def]
    expiry = datetime(2026, 6, 15, 12, 0, 0)  # naive UTC, as google-auth sets it
    deps = make_deps(credentials_for=lambda _alias: _Creds(expiry))

    result = preflight.run_check_oauth(deps=deps, channel=channel.alias, actor=deps.actor)

    assert isinstance(result, ToolResultSuccess)
    assert result.data["oauth_ok"] is True
    assert result.data["channel"] == channel.alias
    # The resolved channel_id lets a consumer assert (zero quota) that the alias is
    # bound to the brand it expects — the check the e2e could only do in Studio.
    assert result.data["channel_id"] == channel.channel_id
    assert result.data["valid_until_unix"] == int(
        expiry.replace(tzinfo=UTC).timestamp()
    )
    assert result.data["token_fp"]  # fingerprint present, never the token itself


def test_check_oauth_dead_grant_reports_not_ok_without_raising(make_deps, channel):  # type: ignore[no-untyped-def]
    def _raise(_alias: str) -> Any:
        raise ChannelOAuthExpired(
            channel_alias=channel.alias,
            token_fp="deadbeef",
            last_refresh_attempt_at=0,
            upstream_error_message="invalid_grant",
        )

    deps = make_deps(credentials_for=_raise)

    result = preflight.run_check_oauth(deps=deps, channel=channel.alias, actor=deps.actor)

    assert isinstance(result, ToolResultSuccess)
    assert result.data["oauth_ok"] is False
    assert result.data["reason"] == "refresh_rejected"
    assert result.data["channel_id"] == channel.channel_id  # known even when refresh fails
    assert result.data["valid_until_unix"] is None
    assert result.data["token_fp"]  # still fingerprinted (a stored grant exists)


def test_check_oauth_no_credential_reports_not_ok(make_deps, channel):  # type: ignore[no-untyped-def]
    deps = make_deps(store=InMemoryTokenStore(), credentials_for=lambda _a: _Creds(None))

    result = preflight.run_check_oauth(deps=deps, channel=channel.alias, actor=deps.actor)

    assert isinstance(result, ToolResultSuccess)
    assert result.data["oauth_ok"] is False
    assert result.data["reason"] == "no_stored_credential"
    assert result.data["channel_id"] == channel.channel_id  # from the registry, not the (absent) grant
    assert result.data["token_fp"] is None


def test_check_oauth_unknown_channel_is_validation_error(make_deps):  # type: ignore[no-untyped-def]
    deps = make_deps(credentials_for=lambda _a: _Creds(None))

    result = preflight.run_check_oauth(deps=deps, channel="ghost", actor=deps.actor)

    assert isinstance(result, ToolResultFailure)
    assert result.error.code == ErrorCode.VALIDATION_ERROR


def test_check_oauth_charges_zero_quota(make_deps, channel, engine):  # type: ignore[no-untyped-def]
    # No quota bucket is seeded for this channel and the probe still succeeds; a
    # quota-spending tool would have written a quota_ledger row. Zero rows proves
    # the pre-flight never touched the Data-v3 ledger.
    deps = make_deps(credentials_for=lambda _alias: _Creds(datetime(2026, 6, 15, 12, 0, 0)))

    preflight.run_check_oauth(deps=deps, channel=channel.alias, actor=deps.actor)

    with engine.connect() as conn:
        charged = conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar()
    assert charged == 0
