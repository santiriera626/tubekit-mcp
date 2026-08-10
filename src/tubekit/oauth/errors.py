"""Channel-level OAuth errors (Plan 00 Seam 11). NEW module owned by Plan 04.

``ChannelOAuthExpired`` is the exception raised when a channel's stored OAuth
grant cannot be refreshed; services map it to ``ErrorCode.OAUTH_CHANNEL_EXPIRED``
via :func:`tubekit.services.errors.to_tool_error`. Carries fingerprints only —
never the refresh token.
"""

from __future__ import annotations


class CredentialUndecryptable(Exception):
    """The stored ciphertext cannot be decrypted with the current master key.

    NOT an expired grant: the credential row is present but unreadable — the
    classic cause is a restored ``state.db`` whose ``master.key`` does not match
    (or vice versa). Mapped to ``precondition_failed`` with a dual remediation:
    restore the MATCHING key if one exists, else re-run setup-channel. Telling
    the operator only "re-auth" would overwrite a credential that the right key
    could still read.
    """

    def __init__(self, *, channel_alias: str) -> None:
        self.channel_alias = channel_alias
        super().__init__(
            f"stored credential for channel {channel_alias!r} cannot be decrypted "
            "with the current master key"
        )


class ChannelOAuthExpired(Exception):
    """A channel's stored OAuth grant cannot be refreshed (-> oauth_channel_expired)."""

    def __init__(
        self,
        *,
        channel_alias: str,
        token_fp: str,
        last_refresh_attempt_at: int,
        upstream_error_message: str,
    ) -> None:
        self.channel_alias = channel_alias
        self.token_fp = token_fp
        self.last_refresh_attempt_at = last_refresh_attempt_at
        self.upstream_error_message = upstream_error_message
        super().__init__(f"OAuth grant expired for channel {channel_alias!r}")
