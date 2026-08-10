"""Per-channel upstream-client routing (regression for the global-client bug).

The composition root must build one upstream client *per channel*, bound to that
channel's own stored credential — not a single client built from whichever
channel happens to be first in the registry. Otherwise a request authorized for
channel B would upload to channel A.
"""

from __future__ import annotations

import pytest

from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.server import _make_client_provider


class SpyClient:
    """Records the credential and client creds it was constructed from."""

    def __init__(
        self,
        *,
        refresh_token: str,
        scopes: list[str],
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> None:
        self.refresh_token = refresh_token
        self.scopes = scopes
        self.client_id = client_id
        self.client_secret = client_secret


def _store_two_channels() -> InMemoryTokenStore:
    store = InMemoryTokenStore()
    store.put(
        channel_alias="alpha", channel_id="UCalpha", gcp_project_id="p",
        refresh_token="1//alpha-token", scopes=["scope.alpha"],
    )
    store.put(
        channel_alias="beta", channel_id="UCbeta", gcp_project_id="p",
        refresh_token="1//beta-token", scopes=["scope.beta"],
    )
    return store


def test_provider_builds_client_from_target_channel_credential() -> None:
    provider = _make_client_provider(None, SpyClient, _store_two_channels())
    assert provider("alpha").refresh_token == "1//alpha-token"
    assert provider("beta").refresh_token == "1//beta-token"


def test_provider_caches_one_client_per_alias() -> None:
    provider = _make_client_provider(None, SpyClient, _store_two_channels())
    assert provider("alpha") is provider("alpha")
    assert provider("alpha") is not provider("beta")


def test_provider_rebuilds_client_when_credential_changes() -> None:
    # A re-consent (`tubekit auth setup-channel` on an existing alias) replaces the
    # stored grant. The provider must drop the cached client bound to the OLD
    # refresh token instead of serving a stale grant until a process restart —
    # regression guard: the server kept the old access token cached in memory
    # (a docker restart was the only workaround).
    store = _store_two_channels()
    provider = _make_client_provider(None, SpyClient, store)
    first = provider("alpha")
    assert first.refresh_token == "1//alpha-token"

    store.put(
        channel_alias="alpha", channel_id="UCalpha", gcp_project_id="p",
        refresh_token="1//alpha-token-NEW", scopes=["scope.alpha", "scope.forcessl"],
    )
    second = provider("alpha")
    assert second is not first
    assert second.refresh_token == "1//alpha-token-NEW"
    assert second.scopes == ["scope.alpha", "scope.forcessl"]
    # an untouched channel is still cached (no needless rebuild).
    assert provider("beta") is provider("beta")


def test_provider_returns_injected_client_for_every_alias() -> None:
    sentinel = object()
    provider = _make_client_provider(sentinel, SpyClient, _store_two_channels())
    assert provider("alpha") is sentinel
    assert provider("beta") is sentinel


def test_provider_raises_when_channel_has_no_credential() -> None:
    provider = _make_client_provider(None, SpyClient, _store_two_channels())
    with pytest.raises(RuntimeError, match="no stored credential"):
        provider("ghost")


def test_provider_passes_client_creds_to_every_client() -> None:
    provider = _make_client_provider(
        None, SpyClient, _store_two_channels(), client_id="cid", client_secret="sec"
    )
    alpha = provider("alpha")
    assert alpha.client_id == "cid"
    assert alpha.client_secret == "sec"
    # still bound to that channel's own refresh token
    assert alpha.refresh_token == "1//alpha-token"
