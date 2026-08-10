from __future__ import annotations

import json
from pathlib import Path

import pytest

from tubekit.oauth.credentials import build_credentials, load_client_secret
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.oauth.store import StoredCredential, fingerprint


def _stored() -> StoredCredential:
    return StoredCredential(
        channel_alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="p",
        refresh_token="1//refresh",
        token_fp=fingerprint("1//refresh"),
        scopes=["s"],
    )


def test_build_credentials_returns_refreshed_object() -> None:
    class _Creds:
        token = "ya29.access"

    def fake_refresh(*, refresh_token: str, scopes: list[str], **_: object) -> object:
        assert refresh_token == "1//refresh"
        return _Creds()

    creds = build_credentials(_stored(), refresh=fake_refresh)
    assert creds.token == "ya29.access"


def test_build_credentials_raises_channel_oauth_expired_on_failure() -> None:
    def boom(*, refresh_token: str, scopes: list[str], **_: object) -> object:
        raise RuntimeError("invalid_grant")

    with pytest.raises(ChannelOAuthExpired) as exc:
        build_credentials(_stored(), refresh=boom)
    assert exc.value.channel_alias == "alpha"
    assert exc.value.token_fp == fingerprint("1//refresh")


def test_build_credentials_normalizes_error_to_safe_taxonomy() -> None:
    # The raw refresh exception can echo the token-endpoint response body, which may
    # contain the refresh token. upstream_error_message must be normalized to a
    # fixed taxonomy slug so a secret can never reach the (immutable, hashed) audit
    # log if a caller later wires oauth_token_expired_detected (audit finding #17).
    leaked = "1//0gREFRESHTOKENplaintext"

    def boom(*, refresh_token: str, scopes: list[str], **_: object) -> object:
        raise RuntimeError(f"invalid_grant: bad refresh_token={leaked} rejected")

    with pytest.raises(ChannelOAuthExpired) as exc:
        build_credentials(_stored(), refresh=boom)
    msg = exc.value.upstream_error_message
    assert msg == "invalid_grant"  # the taxonomy slug, not the raw text
    assert leaked not in msg


def test_build_credentials_unknown_error_is_generic_slug() -> None:
    def boom(*, refresh_token: str, scopes: list[str], **_: object) -> object:
        raise RuntimeError("connection reset by peer to oauth2.googleapis.com")

    with pytest.raises(ChannelOAuthExpired) as exc:
        build_credentials(_stored(), refresh=boom)
    # No known OAuth slug present → a single generic value, never the raw message.
    assert exc.value.upstream_error_message == "refresh_failed"


def test_build_credentials_forwards_client_creds_to_refresh() -> None:
    captured: dict[str, object] = {}

    def fake_refresh(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    build_credentials(
        _stored(), client_id="cid", client_secret="sec", refresh=fake_refresh
    )
    assert captured["client_id"] == "cid"
    assert captured["client_secret"] == "sec"


def test_load_client_secret_extracts_installed_id_and_secret(tmp_path: Path) -> None:
    p = tmp_path / "cs.json"
    p.write_text(json.dumps({"installed": {"client_id": "cid", "client_secret": "sec"}}))
    assert load_client_secret(p) == ("cid", "sec")


def test_load_client_secret_falls_back_to_web_client(tmp_path: Path) -> None:
    p = tmp_path / "cs.json"
    p.write_text(json.dumps({"web": {"client_id": "wid", "client_secret": "wsec"}}))
    assert load_client_secret(p) == ("wid", "wsec")


def test_load_client_secret_missing_client_raises(tmp_path: Path) -> None:
    p = tmp_path / "cs.json"
    p.write_text(json.dumps({"other": {}}))
    with pytest.raises(RuntimeError, match=r"installed.*web|web.*installed"):
        load_client_secret(p)
