"""A fresh install has no channels registry yet (ADR §4 default
``~/.config/tubekit/channels``): booting must yield an empty registry, not a
``FileNotFoundError`` — the quick start registers the stdio server before any
channel exists. An explicit ``channels_path`` that does not exist must still
fail loudly: a typo must never masquerade as zero channels."""

from __future__ import annotations

from pathlib import Path

import pytest

import tubekit.server as server_mod
from tubekit.config import Settings
from tubekit.server import build_app


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    return tmp_path


def test_missing_default_registry_boots_with_zero_channels(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = env / "does-not-exist" / "channels"
    monkeypatch.setattr(server_mod, "DEFAULT_CHANNELS_PATH", missing)
    built = build_app(Settings(), actor_type="stdio", actor_id="local", channels_path=None)
    assert built.ctx.registry.aliases() == []


def test_missing_explicit_registry_still_fails(env: Path) -> None:
    with pytest.raises(FileNotFoundError):
        build_app(
            Settings(),
            actor_type="stdio",
            actor_id="local",
            channels_path=str(env / "typo.toml"),
        )
