"""build_app must let the integration harness inject a network-free
``credentials_for`` provider, exactly as it already accepts fake ``youtube`` /
``analytics`` clients.

Without this seam the upload path's ``oauth_preflight(live_probe=True)`` reaches the *real* google-auth refresh against a fake stored token, raising
``ChannelOAuthExpired`` — which silently red-lined the whole integration suite
because CI never runs it."""

from __future__ import annotations

from pathlib import Path

import pytest

from tubekit.config import Settings
from tubekit.server import build_app


@pytest.fixture
def channels_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    channels = tmp_path / "channels.toml"
    channels.write_text(
        '[alpha]\nchannel_id = "UCalpha0000000"\ngcp_project_id = "p"\n'
        'quota_per_day = 10000\noauth_scopes = []\n',
        encoding="utf-8",
    )
    return str(channels)


def test_build_app_uses_injected_credentials_provider(channels_path: str) -> None:
    sentinel_creds = object()

    def fake_credentials_for(_alias: str) -> object:
        return sentinel_creds

    built = build_app(
        Settings(), actor_type="stdio", actor_id="local",
        channels_path=channels_path, credentials_for=fake_credentials_for,
    )

    assert built.ctx.deps.credentials_for is fake_credentials_for
    assert built.ctx.deps.credentials_for("alpha") is sentinel_creds


def test_build_app_defaults_to_real_credentials_provider(channels_path: str) -> None:
    """When not injected, the real per-channel provider is wired (callable)."""
    built = build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=channels_path
    )
    assert callable(built.ctx.deps.credentials_for)
