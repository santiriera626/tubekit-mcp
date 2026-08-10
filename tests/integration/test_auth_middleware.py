from __future__ import annotations

import hashlib
import time

import pytest
from sqlalchemy import text
from starlette.testclient import TestClient

from tubekit.server import build_app, health_payload
from tubekit.transport.http_main import attach_http_surface, build_http_app

pytestmark = pytest.mark.integration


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
def http_app(settings, channels_file):  # type: ignore[no-untyped-def]
    built = build_app(
        settings, actor_type="http_token", actor_id="pending", channels_path=channels_file
    )
    _seed(
        built.ctx.deps.engine,
        token_id="demo",
        plain="tk_demo",
        channels='["alpha"]',
        tools='["validate_compliance"]',
    )
    attach_http_surface(built)
    return built


def test_healthz_is_unauthenticated(http_app) -> None:  # type: ignore[no-untyped-def]
    payload = health_payload(http_app)
    assert payload["db_status"] == "ok"


def test_unauthenticated_tool_call_is_minus_32001(http_app) -> None:  # type: ignore[no-untyped-def]
    # FastMCP 3.x streamable HTTP requires an MCP session: initialize (capturing
    # the mcp-session-id), send notifications/initialized, then issue the
    # unauthenticated tools/call. The ASGI auth gate (build_http_app) turns the
    # missing Bearer token into a top-level JSON-RPC -32001.
    asgi = build_http_app(http_app)
    accept = {"Accept": "application/json, text/event-stream"}
    with TestClient(asgi) as http:
        init = http.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
            headers=accept,
        )
        session = init.headers["mcp-session-id"]
        session_headers = {**accept, "mcp-session-id": session}
        http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            headers=session_headers,
        )
        resp = http.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "validate_compliance",
                    "arguments": {
                        "channel": "alpha",
                        "metadata": {
                            "title": "x",
                            "description": "y",
                            "tags": [],
                            "ai_disclosure": True,
                            "made_for_kids": False,
                            "category_id": "10",
                        },
                    },
                },
            },
            headers=session_headers,
        )
    body = _parse_jsonrpc(resp)  # type: ignore[no-untyped-call]
    assert body["error"]["code"] == -32001


def _open_session(http):  # type: ignore[no-untyped-def]
    """Run the MCP handshake and return headers carrying the session id."""
    accept = {"Accept": "application/json, text/event-stream"}
    init = http.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        headers=accept,
    )
    session = init.headers["mcp-session-id"]
    session_headers = {**accept, "mcp-session-id": session}
    http.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        headers=session_headers,
    )
    return session_headers


def test_authenticated_tool_call_audits_once(http_app) -> None:  # type: ignore[no-untyped-def]
    """A single authenticated tools/call must authenticate exactly once (audit #5).

    Both the ASGI gate and the actor-stamp middleware used to call authenticate(),
    so every HTTP call wrote TWO identical auth.token_used rows (inflating the hash
    chain) and recorded two rate-limit hits. The gate now authenticates once and
    forwards the resolved Principal to the stamp via the request scope.
    """
    asgi = build_http_app(http_app)
    with TestClient(asgi, client=("203.0.113.5", 12345)) as http:
        session_headers = _open_session(http)  # type: ignore[no-untyped-call]
        http.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "validate_compliance",
                    "arguments": {
                        "channel": "alpha",
                        "metadata": {
                            "title": "x",
                            "description": "y",
                            "tags": [],
                            "ai_disclosure": True,
                            "made_for_kids": False,
                            "category_id": "10",
                        },
                    },
                },
            },
            headers={**session_headers, "Authorization": "Bearer tk_demo"},
        )
    with http_app.ctx.deps.engine.connect() as conn:
        rows = conn.execute(
            text("SELECT COUNT(*) FROM audit_events WHERE event_type = 'auth.token_used'")
        ).scalar_one()
    assert rows == 1


def _parse_jsonrpc(resp):  # type: ignore[no-untyped-def]
    """Parse a JSON-RPC response that may arrive as JSON or SSE (text/event-stream)."""
    import json

    ctype = resp.headers.get("content-type", "")
    if "text/event-stream" in ctype:
        for line in resp.text.splitlines():
            if line.startswith("data:"):
                return json.loads(line[len("data:") :].strip())
        raise AssertionError(f"no SSE data frame in response: {resp.text!r}")
    return resp.json()
