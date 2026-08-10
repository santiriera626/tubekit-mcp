from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from tubekit.cli.channels import app as channels_app
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.oauth.store import fingerprint

runner = CliRunner()


@pytest.fixture(autouse=True)
def _isolate_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # `channels show` now consults the token store; point it at empty tmp paths so
    # tests never read the real ~/.config/tubekit state or the repo's state.db.
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("TUBEKIT_MASTER_KEY_PATH", str(tmp_path / "absent.key"))


@pytest.fixture
def channels_dir(tmp_path: Path) -> Path:
    d = tmp_path / "channels"
    d.mkdir()
    # Plan 02 registry format: one [alias] table per channel (the table name is
    # the alias and populates ChannelConfig.alias).
    (d / "alpha.toml").write_text(
        "[alpha]\n"
        'channel_id = "UC1234567890"\n'
        'gcp_project_id = "demo-project-prod"\n'
        "quota_per_day = 10000\n"
        'oauth_scopes = ["https://www.googleapis.com/auth/youtube.upload"]\n'
    )
    return d


def test_channels_list_shows_alias_and_id(channels_dir: Path) -> None:
    result = runner.invoke(channels_app, ["list", "--channels-dir", str(channels_dir)])
    assert result.exit_code == 0
    assert "alpha" in result.stdout
    assert "UC1234567890" in result.stdout


def test_channels_show_one(channels_dir: Path) -> None:
    result = runner.invoke(channels_app, ["show", "alpha", "--channels-dir", str(channels_dir)])
    assert result.exit_code == 0
    assert "demo-project-prod" in result.stdout
    assert "10000" in result.stdout


def test_channels_show_reports_no_grant_when_store_unavailable(channels_dir: Path) -> None:
    # With no master key / no bootstrapped grant, show still succeeds and says so
    # rather than crashing (read-only inspection command).
    result = runner.invoke(channels_app, ["show", "alpha", "--channels-dir", str(channels_dir)])
    assert result.exit_code == 0
    assert "oauth_scopes (registry)" in result.stdout
    assert "no stored grant" in result.stdout


def test_channels_show_prints_stored_scopes(
    channels_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A re-consent can grant scopes the versioned YAML never declared; show reads
    # them from the stored credential so the operator sees the truth.
    store = InMemoryTokenStore()
    store.put(
        channel_alias="alpha", channel_id="UC1234567890", gcp_project_id="demo-project-prod",
        refresh_token="1//tok", scopes=["https://www.googleapis.com/auth/youtube.force-ssl"],
    )
    monkeypatch.setattr("tubekit.cli.channels._open_token_store", lambda: store)
    result = runner.invoke(channels_app, ["show", "alpha", "--channels-dir", str(channels_dir)])
    assert result.exit_code == 0
    assert "stored_scopes:" in result.stdout
    assert "force-ssl" in result.stdout
    assert f"token_fp: {fingerprint('1//tok')}" in result.stdout


def test_channels_show_unknown_exits_nonzero(channels_dir: Path) -> None:
    result = runner.invoke(channels_app, ["show", "ghost", "--channels-dir", str(channels_dir)])
    assert result.exit_code == 1
    assert "unknown" in result.stdout.lower()
