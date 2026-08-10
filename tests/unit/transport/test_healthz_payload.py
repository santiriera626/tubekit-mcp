from __future__ import annotations

import pytest

from tubekit.config import Settings
from tubekit.server import build_app, health_payload, public_health_payload


@pytest.fixture
def built(migrate_db, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    db = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    channels = tmp_path / "channels.toml"
    channels.write_text(
        '[alpha]\nchannel_id = "UCalpha0000000"\ngcp_project_id = "p"\n'
        'quota_per_day = 10000\noauth_scopes = []\n',
        encoding="utf-8",
    )
    migrate_db(db)
    return build_app(Settings(), actor_type="stdio", actor_id="local", channels_path=str(channels))


@pytest.mark.asyncio
async def test_health_tool_lists_only_the_callers_channels(built, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """`tubekit.health` is exempt from the gate's channel check, so it must do
    the narrowing itself (#7).

    The exemption authorizes the call on the tool dimension alone; without this
    filter one tenant's token would read back the roster of every other project
    on the server through the MCP surface, the same leak the HTTP route just
    closed.
    """
    from tubekit.models.cfg import TokenScope
    from tubekit.transport.request_principal import (
        RequestPrincipal,
        reset_request_principal,
        set_request_principal,
    )

    tool = await built.mcp.get_tool("tubekit.health")

    # In-process caller: no principal bound, nothing is hidden.
    assert (await tool.fn())["channels"] == ["alpha"]

    token = set_request_principal(
        RequestPrincipal(
            actor=("http_token", "t1"),
            token_scope=TokenScope(allowed_channels=["other"], allowed_tools=["*"]),
        )
    )
    try:
        assert (await tool.fn())["channels"] == []
    finally:
        reset_request_principal(token)


def test_public_payload_omits_the_channel_inventory(built) -> None:  # type: ignore[no-untyped-def]
    # The anonymous subset keeps the liveness signals and replaces the per-channel
    # detail with a bare count, so a probe can still tell "configured" from
    # "empty" without learning who is hosted here.
    payload = public_health_payload(built)
    assert "channels" not in payload
    assert payload["channels_configured"] == 1
    assert payload["db_status"] == "ok"


def test_scoped_payload_filters_channels(built) -> None:  # type: ignore[no-untyped-def]
    assert [c["alias"] for c in health_payload(built, allowed_channels=["*"])["channels"]] == [
        "alpha"
    ]
    assert health_payload(built, allowed_channels=["other"])["channels"] == []


def test_healthz_payload_shape(built) -> None:  # type: ignore[no-untyped-def]
    payload = health_payload(built)
    assert payload["version"]
    assert payload["db_status"] == "ok"
    assert payload["otlp_reachable"] is False
    assert isinstance(payload["uptime_seconds"], int)
    assert isinstance(payload["channels"], list)
    for ch in payload["channels"]:
        assert {"alias", "oauth_grant_stored", "quota_bucket"} <= set(ch)


def test_payload_no_longer_advertises_an_expiry_it_cannot_know(built) -> None:  # type: ignore[no-untyped-def]
    """`oauth_valid_until_unix` was always `None` and read as "not bootstrapped".

    The persisted store returns `None` unconditionally — refresh grants have no
    expiry it tracks — so the field carried no information for any channel in
    any state, while five runbooks told operators to verify bootstrap, backup
    restores and master-key rotation by reading it. `check_oauth` is the honest
    source: it performs a real refresh and returns the access token's expiry.
    """
    for ch in health_payload(built)["channels"]:
        assert "oauth_valid_until_unix" not in ch


def test_grant_stored_reflects_whether_a_credential_exists(built) -> None:  # type: ignore[no-untyped-def]
    entry = health_payload(built)["channels"][0]
    assert entry["oauth_grant_stored"] is False

    built.ctx.deps.token_store.put(
        channel_alias="alpha",
        channel_id="UC-test",
        gcp_project_id="proj",
        refresh_token="refresh-token-value",
        scopes=["https://www.googleapis.com/auth/youtube.upload"],
    )

    entry = health_payload(built)["channels"][0]
    assert entry["oauth_grant_stored"] is True
