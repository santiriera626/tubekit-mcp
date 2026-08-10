"""The PUT/HEAD /ingest/{token} route must be mounted on the HTTP app."""

from __future__ import annotations

from pathlib import Path

import pytest

from tubekit.config import Settings
from tubekit.server import build_app
from tubekit.transport.http_main import attach_http_surface, build_http_app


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


def test_ingest_route_is_mounted(channels_path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TUBEKIT_INGEST_DIR", "/ingest")
    monkeypatch.setenv("TUBEKIT_INGEST_UPLOAD_URL_BASE", "https://tubekit.example")
    built = build_app(Settings(), actor_type="http_token", actor_id="pending",
                      channels_path=channels_path)
    attach_http_surface(built)
    app = build_http_app(built)
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/ingest/{token}" in paths
