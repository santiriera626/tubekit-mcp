from __future__ import annotations

import pytest

from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.oauth.store import StoredCredential, TokenStore, fingerprint


def test_fingerprint_is_first_8_hex_of_sha256() -> None:
    fp = fingerprint("1//super-secret-refresh-token")
    assert len(fp) == 8
    assert all(c in "0123456789abcdef" for c in fp)


def test_in_memory_satisfies_protocol() -> None:
    store: TokenStore = InMemoryTokenStore()
    assert isinstance(store, TokenStore)


def test_put_then_get_returns_credential() -> None:
    store = InMemoryTokenStore()
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="demo-project-prod",
        refresh_token="1//abc",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    cred = store.get("alpha")
    assert isinstance(cred, StoredCredential)
    assert cred.channel_alias == "alpha"
    assert cred.refresh_token == "1//abc"
    assert cred.token_fp == fingerprint("1//abc")


def test_get_unknown_returns_none() -> None:
    assert InMemoryTokenStore().get("nope") is None


def test_rotate_replaces_token_and_returns_old_and_new_fp() -> None:
    store = InMemoryTokenStore()
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//old",
        scopes=["s"],
    )
    old_fp, new_fp = store.rotate("alpha", new_refresh_token="1//new")
    assert old_fp == fingerprint("1//old")
    assert new_fp == fingerprint("1//new")
    assert store.get("alpha").refresh_token == "1//new"  # type: ignore[union-attr]


def test_revoke_marks_credential_and_get_returns_none() -> None:
    store = InMemoryTokenStore()
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//abc",
        scopes=["s"],
    )
    store.revoke("alpha")
    assert store.get("alpha") is None


def test_rotate_unknown_raises_keyerror() -> None:
    with pytest.raises(KeyError):
        InMemoryTokenStore().rotate("nope", new_refresh_token="x")


def test_read_accessors_round_trip() -> None:
    store = InMemoryTokenStore()
    store.put(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//abc",
        scopes=["s"],
    )
    assert store.get_refresh_token("alpha") == "1//abc"
    assert store.fingerprint("alpha") == fingerprint("1//abc")
    assert store.get_refresh_token("nope") is None
    assert store.fingerprint("nope") is None
