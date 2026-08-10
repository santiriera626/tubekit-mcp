from __future__ import annotations

from pathlib import Path

import pytest

from tubekit.channels.errors import UnknownChannel
from tubekit.channels.registry import ChannelRegistry
from tubekit.models.cfg import ChannelConfig

_TWO_CHANNELS = """
[alpha]
channel_id = "UCalpha0000000"
gcp_project_id = "demo-project-prod"
quota_per_day = 10000
oauth_scopes = ["https://www.googleapis.com/auth/youtube.upload"]

[beta]
channel_id = "UCbeta0000000"
gcp_project_id = "demo-project-beta"
quota_per_day = 8400
oauth_scopes = ["https://www.googleapis.com/auth/youtube.upload"]
"""


def _write(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_load_single_file_and_resolve(tmp_path: Path) -> None:
    reg = ChannelRegistry.load(_write(tmp_path / "channels.toml", _TWO_CHANNELS))
    cfg = reg.resolve("alpha")
    assert isinstance(cfg, ChannelConfig)
    assert cfg.alias == "alpha"
    assert cfg.channel_id == "UCalpha0000000"
    assert cfg.gcp_project_id == "demo-project-prod"
    assert cfg.quota_per_day == 10000


def test_aliases_are_sorted(tmp_path: Path) -> None:
    reg = ChannelRegistry.load(_write(tmp_path / "channels.toml", _TWO_CHANNELS))
    assert reg.aliases() == ["alpha", "beta"]


def test_load_directory_of_toml_files(tmp_path: Path) -> None:
    # The ADR `channels/` layout: one or more *.toml files in a directory.
    d = tmp_path / "channels"
    d.mkdir()
    _write(
        d / "alpha.toml",
        '[alpha]\nchannel_id = "UCalpha0000000"\ngcp_project_id = "p1"\n'
        "quota_per_day = 10000\noauth_scopes = []\n",
    )
    _write(
        d / "beta.toml",
        '[beta]\nchannel_id = "UCbeta0000000"\ngcp_project_id = "p2"\n'
        "quota_per_day = 8400\noauth_scopes = []\n",
    )
    reg = ChannelRegistry.load(d)
    assert reg.aliases() == ["alpha", "beta"]
    assert reg.resolve("beta").gcp_project_id == "p2"


def test_unknown_alias_raises_with_close_suggestions(tmp_path: Path) -> None:
    reg = ChannelRegistry.load(_write(tmp_path / "channels.toml", _TWO_CHANNELS))
    with pytest.raises(UnknownChannel) as ei:
        reg.resolve("alphs")  # 1 edit from "alpha"
    assert "alpha" in ei.value.suggestions
    assert "beta" not in ei.value.suggestions  # distance > 2 from "alphs"


def test_unknown_alias_far_from_everything_has_no_suggestions(tmp_path: Path) -> None:
    reg = ChannelRegistry.load(_write(tmp_path / "channels.toml", _TWO_CHANNELS))
    with pytest.raises(UnknownChannel) as ei:
        reg.resolve("zzzzzzzz")
    assert ei.value.suggestions == []
    assert ei.value.alias == "zzzzzzzz"


def test_empty_registry_resolve_raises(tmp_path: Path) -> None:
    reg = ChannelRegistry.load(_write(tmp_path / "channels.toml", ""))
    assert reg.aliases() == []
    with pytest.raises(UnknownChannel):
        reg.resolve("alpha")


def test_table_key_must_match_loaded_alias(tmp_path: Path) -> None:
    reg = ChannelRegistry.load(_write(tmp_path / "channels.toml", _TWO_CHANNELS))
    # The TOML table name IS the alias; ChannelConfig.alias is populated from it.
    assert reg.resolve("beta").alias == "beta"
