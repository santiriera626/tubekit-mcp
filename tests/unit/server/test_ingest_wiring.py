"""Settings.ingest_dir must reach ServiceDeps (the upload service builds the
validation_error suggestion from it — unwired, every deployment would emit the
generic 'no ingest directory configured' hint even with the volume mounted)."""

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


def test_build_app_wires_ingest_dir_into_deps(
    channels_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TUBEKIT_INGEST_DIR", "/ingest")
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    assert built.ctx.deps.ingest_dir == "/ingest"


def test_build_app_defaults_ingest_dir_to_none(
    channels_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TUBEKIT_INGEST_DIR", raising=False)
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    assert built.ctx.deps.ingest_dir is None


def test_build_app_wires_ingest_upload_config_when_url_base_set(
    channels_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TUBEKIT_INGEST_DIR", "/ingest")
    monkeypatch.setenv("TUBEKIT_INGEST_UPLOAD_URL_BASE", "https://tubekit.example")
    monkeypatch.setenv("TUBEKIT_INGEST_UPLOAD_TTL_SECONDS", "120")
    monkeypatch.setenv("TUBEKIT_INGEST_MAX_BYTES", "999")
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    cfg = built.ctx.deps.ingest_upload
    assert cfg is not None
    assert cfg.url_base == "https://tubekit.example"
    assert cfg.ttl_seconds == 120
    assert cfg.max_bytes == 999


def test_build_app_leaves_ingest_upload_none_without_url_base(
    channels_path: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TUBEKIT_INGEST_UPLOAD_URL_BASE", raising=False)
    built = build_app(Settings(), actor_type="stdio", actor_id="local",
                      channels_path=channels_path)
    assert built.ctx.deps.ingest_upload is None
