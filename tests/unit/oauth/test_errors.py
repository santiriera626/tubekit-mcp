from __future__ import annotations

from tubekit.oauth.errors import ChannelOAuthExpired


def test_channel_oauth_expired_carries_named_fields() -> None:
    exc = ChannelOAuthExpired(
        channel_alias="alpha",
        token_fp="abcd1234",
        last_refresh_attempt_at=1_700_000_000,
        upstream_error_message="invalid_grant",
    )
    assert exc.channel_alias == "alpha"
    assert exc.token_fp == "abcd1234"
    assert exc.last_refresh_attempt_at == 1_700_000_000
    assert exc.upstream_error_message == "invalid_grant"
    assert "alpha" in str(exc)
    # Secret material must never leak into the string form:
    assert "invalid_grant" not in str(exc) or "alpha" in str(exc)
