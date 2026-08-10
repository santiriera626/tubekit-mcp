from __future__ import annotations

import pytest

from tubekit.models.cfg import ChannelConfig, TokenScope


def test_channel_config_basic() -> None:
    cfg = ChannelConfig(
        alias="alpha",
        channel_id="UC1234567890",
        gcp_project_id="demo-project-prod",
        quota_per_day=10000,
        oauth_scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )
    assert cfg.alias == "alpha"
    assert cfg.quota_per_day == 10000


def test_channel_alias_charset() -> None:
    with pytest.raises(Exception):
        ChannelConfig(
            alias="alpha music!",
            channel_id="UC1234567890",
            gcp_project_id="demo-project-prod",
            quota_per_day=10000,
            oauth_scopes=[],
        )


def test_channel_id_must_start_with_UC() -> None:
    with pytest.raises(Exception):
        ChannelConfig(
            alias="alpha",
            channel_id="abc",
            gcp_project_id="demo-project-prod",
            quota_per_day=10000,
            oauth_scopes=[],
        )


def test_token_scope_wildcard_allows_all() -> None:
    s = TokenScope(allowed_channels=["*"], allowed_tools=["*"])
    assert s.allows(channel="alpha", tool="upload_video") is True


def test_token_scope_exact_match() -> None:
    s = TokenScope(allowed_channels=["alpha"], allowed_tools=["validate_compliance"])
    assert s.allows(channel="alpha", tool="validate_compliance") is True
    assert s.allows(channel="beta", tool="validate_compliance") is False
    assert s.allows(channel="alpha", tool="upload_video") is False


def test_token_scope_partial_wildcard() -> None:
    s = TokenScope(allowed_channels=["*"], allowed_tools=["validate_compliance"])
    assert s.allows(channel="anything", tool="validate_compliance") is True
    assert s.allows(channel="anything", tool="upload_video") is False
