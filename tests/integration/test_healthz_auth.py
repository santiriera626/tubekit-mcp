"""`GET /healthz` must not hand the channel inventory to anonymous callers (#7).

The D9 payload lists every managed channel alias plus the unix timestamp each
OAuth grant expires at, and the route was served with no credential check at
all. On a server hosting several projects that is the identity of every tenant,
a ready-made dictionary of valid `channel` arguments to probe the auth gate
with, and the window in which each credential is re-consented.

The probe still has to work: the container HEALTHCHECK only demands a 200, so a
missing or bad Bearer DEGRADES the payload rather than being refused.
"""

from __future__ import annotations

import hashlib
import time

import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from tubekit.server import build_app
from tubekit.transport.http_main import attach_http_surface, build_http_app

pytestmark = pytest.mark.integration

_PUBLIC_KEYS = {
    "version",
    "uptime_seconds",
    "db_status",
    "otlp_reachable",
    "channels_configured",
}


def _seed(engine, *, token_id, plain, channels, tools) -> None:  # type: ignore[no-untyped-def]
    sha = hashlib.sha256(plain.encode()).hexdigest()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO api_tokens
                (token_id, name, sha256_token, allowed_channels, allowed_tools, created_at)
                VALUES (:tid, :tid, :sha, :ch, :tl, :ts)
                """
            ),
            {"tid": token_id, "sha": sha, "ch": channels, "tl": tools, "ts": int(time.time())},
        )


@pytest.fixture
def client(settings, channels_file):  # type: ignore[no-untyped-def]
    built = build_app(
        settings, actor_type="http_token", actor_id="pending", channels_path=channels_file
    )
    engine = built.ctx.deps.engine
    _seed(engine, token_id="ops", plain="tk_ops", channels='["*"]', tools='["*"]')
    _seed(engine, token_id="one", plain="tk_one", channels='["alpha"]', tools='["*"]')
    _seed(engine, token_id="notool", plain="tk_notool", channels='["*"]',
          tools='["upload_video"]')
    attach_http_surface(built)
    with TestClient(build_http_app(built)) as http:
        yield http


def test_anonymous_probe_gets_liveness_without_the_inventory(client) -> None:  # type: ignore[no-untyped-def]
    resp = client.get("/healthz")

    assert resp.status_code == 200  # the container HEALTHCHECK only needs this
    payload = resp.json()
    assert set(payload) == _PUBLIC_KEYS
    assert payload["db_status"] == "ok"
    # The count is enough to tell "configured" from "empty" without naming anyone.
    assert payload["channels_configured"] == 2
    assert "alpha" not in resp.text
    assert "beta" not in resp.text


def test_authenticated_operator_still_sees_the_full_payload(client) -> None:  # type: ignore[no-untyped-def]
    resp = client.get("/healthz", headers={"Authorization": "Bearer tk_ops"})

    assert resp.status_code == 200
    channels = resp.json()["channels"]
    assert {c["alias"] for c in channels} == {"alpha", "beta"}
    for entry in channels:
        assert {"alias", "oauth_grant_stored", "quota_bucket"} <= set(entry)


def test_detail_is_narrowed_to_the_token_channel_scope(client) -> None:  # type: ignore[no-untyped-def]
    """A tenant's token must not enumerate the other tenants on the box.

    Same rule the channel-less report tools already follow: the gate authorizes,
    the payload is filtered by the stamped scope.
    """
    resp = client.get("/healthz", headers={"Authorization": "Bearer tk_one"})

    assert resp.status_code == 200
    assert [c["alias"] for c in resp.json()["channels"]] == ["alpha"]
    assert "beta" not in resp.text


@pytest.mark.parametrize(
    "header",
    [
        pytest.param("Bearer tk_doesnotexist", id="unknown-token"),
        pytest.param("Bearer garbage", id="malformed-token"),
        pytest.param("Basic tk_ops", id="wrong-scheme"),
        pytest.param("", id="empty-header"),
    ],
)
def test_a_bad_credential_degrades_rather_than_refusing(client, header: str) -> None:  # type: ignore[no-untyped-def]
    """Never 401 here: the Dockerfile HEALTHCHECK reads the status code only, so
    refusing would mark a perfectly healthy container unhealthy."""
    resp = client.get("/healthz", headers={"Authorization": header})

    assert resp.status_code == 200
    assert set(resp.json()) == _PUBLIC_KEYS


def test_token_without_the_health_tool_in_scope_degrades(client) -> None:  # type: ignore[no-untyped-def]
    # Scope is enforced on the tool dimension too: `tubekit.health` is the tool
    # this route mirrors, so a token not allowed to call it does not get the
    # detail through the back door.
    resp = client.get("/healthz", headers={"Authorization": "Bearer tk_notool"})

    assert resp.status_code == 200
    assert set(resp.json()) == _PUBLIC_KEYS
