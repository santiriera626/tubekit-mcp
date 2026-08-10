from __future__ import annotations

from pathlib import Path

import pytest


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
