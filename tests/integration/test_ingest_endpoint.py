"""End-to-end PUT /ingest/{token} over the real ASGI app (proves the wiring)."""

from __future__ import annotations

import hashlib

import pytest
from starlette.testclient import TestClient

from tubekit import api_tokens
from tubekit.config import Settings
from tubekit.ingest import ledger
from tubekit.server import build_app
from tubekit.transport.http_main import attach_http_surface, build_http_app

pytestmark = pytest.mark.integration


@pytest.fixture
def built(settings, channels_file, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    # The `settings` fixture already migrated the DB at TUBEKIT_STATE_DB_PATH;
    # set the ingest env vars and re-instantiate so build_app brokers uploads.
    monkeypatch.setenv("TUBEKIT_INGEST_DIR", str(tmp_path / "ingest"))
    monkeypatch.setenv("TUBEKIT_INGEST_UPLOAD_URL_BASE", "https://tubekit.example")
    (tmp_path / "ingest").mkdir()
    app = build_app(Settings(), actor_type="http_token", actor_id="pending",
                    channels_path=channels_file)
    attach_http_surface(app)
    return app


def test_put_uploads_verifies_and_publishes(built) -> None:  # type: ignore[no-untyped-def]
    payload = b"a-real-mp4-ish-blob" * 100
    issued = ledger.issue(
        built.ctx.deps.engine, channel_alias="alpha", filename="cabin.mp4",
        size_bytes=len(payload), video_sha256=hashlib.sha256(payload).hexdigest(),
        ttl_seconds=3600,
    )
    token = api_tokens.issue_token(
        built.ctx.deps.engine, name="mm", allowed_channels=["alpha"],
        allowed_tools=["request_ingest_upload"],
    )
    asgi = build_http_app(built)
    with TestClient(asgi, client=("10.0.0.1", 12345)) as http:
        resp = http.put(
            f"/ingest/{issued.plain_token}", content=payload,
            headers={"Authorization": f"Bearer {token.plain}"},
        )
    assert resp.status_code == 201
    assert resp.json()["video_path"].endswith("/cabin.mp4")


def test_ingest_shares_rate_limit_window_with_surface(built) -> None:  # type: ignore[no-untyped-def]
    """The ingest routes must share one rate-limit window with the rest of the HTTP
    surface (audit #5). A token's per-minute budget consumed through the canonical
    authenticator wired by attach_http_surface leaves the ingest route rate-limited.
    Before the fix the ingest routes built their own TokenAuthenticator (a third,
    uncoordinated _SlidingWindow), so the HEAD below would slip through with 200.
    """
    token = api_tokens.issue_token(
        built.ctx.deps.engine, name="mm", allowed_channels=["alpha"],
        allowed_tools=["request_ingest_upload"], rate_limit_per_min=1,
    )
    issued = ledger.issue(
        built.ctx.deps.engine, channel_alias="alpha", filename="cabin.mp4",
        size_bytes=10, video_sha256=hashlib.sha256(b"x").hexdigest(), ttl_seconds=3600,
    )
    # Consume the token's single per-minute slot on the canonical authenticator.
    assert built.http_authenticator is not None
    built.http_authenticator.authenticate(
        header=f"Bearer {token.plain}", tool="request_ingest_upload",
        channel="alpha", client_ip="10.0.0.1",
    )
    asgi = build_http_app(built)
    with TestClient(asgi, client=("10.0.0.1", 12345)) as http:
        resp = http.head(
            f"/ingest/{issued.plain_token}",
            headers={"Authorization": f"Bearer {token.plain}"},
        )
    assert resp.status_code == 429


def test_put_without_bearer_is_401(built) -> None:  # type: ignore[no-untyped-def]
    issued = ledger.issue(
        built.ctx.deps.engine, channel_alias="alpha", filename="cabin.mp4",
        size_bytes=3, video_sha256=hashlib.sha256(b"abc").hexdigest(), ttl_seconds=3600,
    )
    asgi = build_http_app(built)
    with TestClient(asgi, client=("10.0.0.1", 12345)) as http:
        resp = http.put(f"/ingest/{issued.plain_token}", content=b"abc")
    assert resp.status_code == 401
