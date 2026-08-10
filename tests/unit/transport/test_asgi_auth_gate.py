"""ASGI replay contract for the Bearer auth gate (regression for the SSE handshake).

The gate buffers the request body so it can inspect the JSON-RPC method, then
replays it to the wrapped MCP app. After the body is exhausted, the Streamable
HTTP transport calls ``receive()`` again to watch for a client disconnect while
it streams the ``initialize`` SSE response. The replay MUST delegate those later
reads to the *real* receive channel; fabricating an ``http.disconnect`` makes the
transport believe the client vanished and abort the stream mid-response, so no
real MCP client (only the in-process TestClient) can complete a handshake.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

import pytest
from sqlalchemy import text
from starlette.types import Message, Receive, Scope, Send

from tubekit.db import make_engine
from tubekit.transport.auth_middleware import (
    AuthError,
    JsonRpcCode,
    Principal,
    TokenAuthenticator,
)
from tubekit.transport.http_main import _AuthASGIMiddleware


def _dummy_authenticator() -> TokenAuthenticator:
    # The scenario below never authenticates (the POST is an `initialize`, not a
    # `tools/call`), so the authenticator is never invoked; TokenAuthenticator stores
    # the engine without touching it, so a sentinel object is sufficient.
    return TokenAuthenticator(object())  # type: ignore[arg-type]


def test_replay_delegates_later_reads_to_real_receive() -> None:
    seen: list[Message] = []

    async def spy_app(scope: Scope, receive: Receive, send: Send) -> None:
        # First read: the buffered/replayed request body.
        seen.append(await receive())
        # Second read: the transport watching for a disconnect mid-stream.
        seen.append(await receive())

    # The real client's later message — a *genuine* disconnect object. Identity
    # comparison distinguishes it from a synthetic dict fabricated by the gate.
    real_disconnect: Message = {"type": "http.disconnect"}
    body = b'{"jsonrpc":"2.0","id":0,"method":"initialize","params":{}}'
    inbound: list[Message] = [
        {"type": "http.request", "body": body, "more_body": False},
        real_disconnect,
    ]
    cursor = {"i": 0}

    async def real_receive() -> Message:
        msg = inbound[cursor["i"]]
        cursor["i"] += 1
        return msg

    async def send(_message: Message) -> None:  # pragma: no cover - unused
        pass

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "headers": [],
        "client": ("1.2.3.4", 0),
    }

    middleware = _AuthASGIMiddleware(
        spy_app, authenticator=_dummy_authenticator(), max_body_bytes=4 * 1024 * 1024
    )
    asyncio.run(middleware(scope, real_receive, send))

    assert seen[0]["type"] == "http.request"
    assert seen[0]["body"] == body
    # The second read must be the real client's message, not a fabricated one.
    assert seen[1] is real_disconnect


def test_oversized_streamed_body_rejected_before_buffering() -> None:
    """H1: a body exceeding the cap is rejected with a 413 JSON-RPC error without
    buffering the whole body or invoking the downstream app — closing the pre-auth
    memory-exhaustion DoS."""
    downstream_called = {"v": False}

    async def spy_app(scope: Scope, receive: Receive, send: Send) -> None:
        downstream_called["v"] = True

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    # Three 800-byte chunks = 2400 bytes, over the 1024-byte cap.
    chunks: list[Message] = [
        {"type": "http.request", "body": b"x" * 800, "more_body": True},
        {"type": "http.request", "body": b"x" * 800, "more_body": True},
        {"type": "http.request", "body": b"x" * 800, "more_body": False},
    ]
    reads = {"n": 0}

    async def receive() -> Message:
        i = reads["n"]
        reads["n"] += 1
        return chunks[i]

    scope: Scope = {"type": "http", "method": "POST", "headers": [], "client": ("1.2.3.4", 0)}
    mw = _AuthASGIMiddleware(spy_app, authenticator=_dummy_authenticator(), max_body_bytes=1024)
    asyncio.run(mw(scope, receive, send))

    assert downstream_called["v"] is False
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    # Stopped reading early — did not drain the whole (potentially multi-GB) body.
    assert reads["n"] < len(chunks)


def test_oversized_content_length_rejected_without_reading_body() -> None:
    """H1: an oversized Content-Length is rejected before a single body chunk is read."""

    async def spy_app(scope: Scope, receive: Receive, send: Send) -> None:  # pragma: no cover
        raise AssertionError("downstream must not be reached")

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    read = {"called": False}

    async def receive() -> Message:  # pragma: no cover
        read["called"] = True
        return {"type": "http.request", "body": b"", "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "headers": [(b"content-length", b"99999999")],
        "client": ("1.2.3.4", 0),
    }
    mw = _AuthASGIMiddleware(spy_app, authenticator=_dummy_authenticator(), max_body_bytes=1024)
    asyncio.run(mw(scope, receive, send))

    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 413
    assert read["called"] is False  # rejected without reading the body


# --- Channel-less tool authorization gate (Task 9) -------------------------
#
# These drive the real ASGI gate over a DB-backed authenticator so the whole
# `tools/call` path is exercised: the middleware pulls `channel` out of
# `arguments` (absent => None) and hands it to authenticate(), whose scope
# check now exempts CHANNELLESS_TOOLS from the channel dimension only.


def _seed_token(engine, *, token_id, plain, channels, tools, **kw) -> None:  # type: ignore[no-untyped-def]
    sha = hashlib.sha256(plain.encode()).hexdigest()
    cols = {
        "token_id": token_id,
        "name": token_id,
        "sha256_token": sha,
        "allowed_channels": channels,
        "allowed_tools": tools,
        "rate_limit_per_min": kw.get("rate_limit_per_min"),
        "rate_limit_per_day": kw.get("rate_limit_per_day"),
        "created_at": kw.get("created_at", int(time.time())),
        "expires_at": kw.get("expires_at"),
        "revoked_at": kw.get("revoked_at"),
        "revoked_reason": kw.get("revoked_reason"),
    }
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO api_tokens
                (token_id, name, sha256_token, allowed_channels, allowed_tools,
                 rate_limit_per_min, rate_limit_per_day, created_at, expires_at,
                 revoked_at, revoked_reason)
                VALUES (:token_id, :name, :sha256_token, :allowed_channels, :allowed_tools,
                 :rate_limit_per_min, :rate_limit_per_day, :created_at, :expires_at,
                 :revoked_at, :revoked_reason)
                """
            ),
            cols,
        )


@pytest.fixture
def engine(migrate_db, tmp_path):  # type: ignore[no-untyped-def]
    db = tmp_path / "state.db"
    # No TUBEKIT_STATE_DB_PATH env var: the authenticator gets an explicit
    # make_engine(str(db)); the env var is never read on this path.
    migrate_db(db)
    return make_engine(str(db))


def _drive_tools_call(
    authenticator: TokenAuthenticator,
    *,
    token: str,
    tool: str,
    arguments: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    """Drive the ASGI gate with a real ``tools/call`` POST for ``token``.

    Returns ``(downstream_reached, response_json)``: on a passing gate the
    downstream app is reached and no error envelope is sent (``response_json``
    is ``None``); on rejection the downstream is never reached and
    ``response_json`` carries the JSON-RPC error frame.
    """
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
    ).encode()

    downstream = {"reached": False}

    async def spy_app(scope: Scope, receive: Receive, send: Send) -> None:
        downstream["reached"] = True
        await receive()  # consume the replayed body, as the real MCP app does

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "client": ("1.2.3.4", 0),
    }
    middleware = _AuthASGIMiddleware(
        spy_app, authenticator=authenticator, max_body_bytes=4 * 1024 * 1024
    )
    asyncio.run(middleware(scope, receive, send))

    body_msg = next((m for m in sent if m["type"] == "http.response.body"), None)
    response_json = json.loads(body_msg["body"]) if body_msg is not None else None
    return downstream["reached"], response_json


# --- Malformed JSON-RPC field shapes (audit 2026-07-31 #10) ----------------
#
# `params`, `params.name` and `params.arguments` arrive from an UNAUTHENTICATED
# client, so the gate must not assume their JSON types. Reading them with `.get`
# behind a mere `or {}` guard raised AttributeError at the trust boundary: a
# 500 with a full traceback per request, written before authenticate() ran, so
# outside both the per-token rate limit and the audit chain.


def _drive_raw_body(
    authenticator: TokenAuthenticator, body: bytes, *, header: bytes | None = None
) -> tuple[bool, dict[str, Any] | None]:
    """Drive the ASGI gate with an arbitrary raw POST body.

    Unlike :func:`_drive_tools_call` this does not build the JSON-RPC frame, so
    it can send field shapes a well-behaved client never would.
    """
    downstream = {"reached": False}

    async def spy_app(scope: Scope, receive: Receive, send: Send) -> None:
        downstream["reached"] = True
        await receive()

    sent: list[Message] = []

    async def send(message: Message) -> None:
        sent.append(message)

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    scope: Scope = {
        "type": "http",
        "method": "POST",
        "headers": [(b"authorization", header)] if header is not None else [],
        "client": ("1.2.3.4", 0),
    }
    middleware = _AuthASGIMiddleware(
        spy_app, authenticator=authenticator, max_body_bytes=4 * 1024 * 1024
    )
    asyncio.run(middleware(scope, receive, send))

    body_msg = next((m for m in sent if m["type"] == "http.response.body"), None)
    response_json = json.loads(body_msg["body"]) if body_msg is not None else None
    return downstream["reached"], response_json


@pytest.mark.parametrize(
    "params",
    [
        pytest.param([1], id="params-is-a-list"),
        pytest.param("x", id="params-is-a-string"),
        pytest.param({"name": "upload_video", "arguments": "x"}, id="arguments-is-a-string"),
        pytest.param({"name": "upload_video", "arguments": [1]}, id="arguments-is-a-list"),
        pytest.param({"name": 7, "arguments": {}}, id="name-is-a-number"),
    ],
)
def test_malformed_params_are_denied_not_crashed(params: Any) -> None:
    """A non-object `params`/`arguments`/`name` must fall through the typed
    denial path, not raise out of the gate."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}).encode()
    reached, response = _drive_raw_body(_dummy_authenticator(), body)

    assert reached is False
    assert response is not None
    # No Bearer header at all, so the typed answer is AUTH_REQUIRED — reached
    # only because the gate got as far as calling authenticate().
    assert response["error"]["code"] == int(JsonRpcCode.AUTH_REQUIRED)


def test_non_string_channel_and_tool_never_reach_authenticate() -> None:
    """The gate coerces `name`/`channel` to the types authenticate() declares.

    `channel` is stamped straight into the append-only audit chain
    (auth_middleware._audit -> append_event(channel_alias=...)), so letting a
    client-controlled int through would put a non-string in a sealed row_hash.
    """
    seen: dict[str, Any] = {}

    class _SpyAuthenticator:
        def authenticate(self, **kwargs: Any) -> Principal:
            seen.update(kwargs)
            raise AuthError(JsonRpcCode.AUTH_REQUIRED, "stop here")

    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": 7, "arguments": {"channel": 123}},
        }
    ).encode()
    _drive_raw_body(_SpyAuthenticator(), body)  # type: ignore[arg-type]

    assert seen["channel"] is None
    assert seen["tool"] == ""


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        pytest.param(("1.2.3.4", 0), "1.2.3.4", id="plain-ipv4-passes-through"),
        pytest.param(("2001:db8::1", 0), "2001:db8::1", id="ipv6-passes-through"),
        pytest.param(("not-an-ip", 0), "0.0.0.0", id="unparseable-degrades"),
        pytest.param(("", 0), "0.0.0.0", id="empty-degrades"),
        pytest.param(None, "0.0.0.0", id="absent-degrades"),
    ],
)
def test_client_ip_is_validated_before_reaching_the_audit_chain(
    client: tuple[str, int] | None, expected: str
) -> None:
    """Guard for the fix to #5: enabling `proxy_headers` makes scope["client"]
    a value derived from a client-supplied header, no longer guaranteed to parse
    as an IP. `auth_token_used` feeds it to `_ip_slash24`, which raises
    ValueError on malformed input — and the gate only catches AuthError, so that
    surfaced as a 500 with no audit row at all. Degrade to 0.0.0.0 instead."""
    seen: dict[str, Any] = {}

    class _SpyAuthenticator:
        def authenticate(self, **kwargs: Any) -> Principal:
            seen.update(kwargs)
            raise AuthError(JsonRpcCode.AUTH_REQUIRED, "stop here")

    downstream = {"reached": False}

    async def spy_app(scope: Scope, receive: Receive, send: Send) -> None:  # pragma: no cover
        downstream["reached"] = True

    async def send(_message: Message) -> None:
        pass

    body = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "x"}}
    ).encode()

    async def receive() -> Message:
        return {"type": "http.request", "body": body, "more_body": False}

    scope: Scope = {"type": "http", "method": "POST", "headers": [], "client": client}
    middleware = _AuthASGIMiddleware(
        spy_app,
        authenticator=_SpyAuthenticator(),  # type: ignore[arg-type]
        max_body_bytes=4 * 1024 * 1024,
    )
    asyncio.run(middleware(scope, receive, send))

    assert seen["client_ip"] == expected


def test_channelless_portfolio_tool_passes_gate_for_channel_scoped_token(engine) -> None:  # type: ignore[no-untyped-def]
    # Channel-scoped token, but get_portfolio_report carries no channel: the gate
    # authorizes on tool scope alone; per-channel filtering happens later in the
    # service via the stamped TokenScope.
    _seed_token(engine, token_id="p1", plain="tk_portfolio", channels='["alpha"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    reached, response = _drive_tools_call(
        auth, token="tk_portfolio", tool="get_portfolio_report", arguments={}
    )
    assert response is None
    assert reached is True


def test_channelless_comments_digest_tool_passes_gate_for_channel_scoped_token(engine) -> None:  # type: ignore[no-untyped-def]
    # get_comments_digest takes `channels` (plural, optional), never a singular
    # `channel` — same channel-less shape as get_portfolio_report, so it needs
    # the same gate exemption; the service filters by the stamped TokenScope.
    _seed_token(engine, token_id="d1", plain="tk_digest", channels='["alpha"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    reached, response = _drive_tools_call(
        auth, token="tk_digest", tool="get_comments_digest", arguments={}
    )
    assert response is None
    assert reached is True


def test_channelless_call_to_channel_tool_still_fails_scope(engine) -> None:  # type: ignore[no-untyped-def]
    # A non-exempt tool with no channel claim must still be rejected exactly as
    # today: the channel dimension of the scope is not satisfied.
    _seed_token(engine, token_id="p2", plain="tk_channel", channels='["alpha"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    reached, response = _drive_tools_call(
        auth, token="tk_channel", tool="get_channel_report", arguments={}
    )
    assert reached is False
    assert response is not None
    assert response["error"]["code"] == int(JsonRpcCode.AUTH_INSUFFICIENT_SCOPE)


def test_portfolio_tool_denied_when_tool_not_allowed(engine) -> None:  # type: ignore[no-untyped-def]
    # The exemption covers only the channel dimension; tool scope is still
    # enforced, so a token without get_portfolio_report in allowed_tools is denied.
    _seed_token(engine, token_id="p3", plain="tk_wrongtool", channels='["*"]', tools='["upload_video"]')
    auth = TokenAuthenticator(engine)
    reached, response = _drive_tools_call(
        auth, token="tk_wrongtool", tool="get_portfolio_report", arguments={}
    )
    assert reached is False
    assert response is not None
    assert response["error"]["code"] == int(JsonRpcCode.AUTH_INSUFFICIENT_SCOPE)


def test_channelled_portfolio_call_still_enforces_channel_scope(engine) -> None:  # type: ignore[no-untyped-def]
    # The exemption is gated on `channel is None`: a get_portfolio_report call that
    # DOES carry a channel is authorized on BOTH dimensions, so a channel outside
    # the token's scope is rejected. Pins the `channel is None` guard — a mutation
    # exempting the tool regardless of channel would let this through.
    _seed_token(
        engine, token_id="p4", plain="tk_channelled",
        channels='["alpha"]', tools='["get_portfolio_report"]',
    )
    auth = TokenAuthenticator(engine)
    reached, response = _drive_tools_call(
        auth, token="tk_channelled", tool="get_portfolio_report",
        arguments={"channel": "other"},
    )
    assert reached is False
    assert response is not None
    assert response["error"]["code"] == int(JsonRpcCode.AUTH_INSUFFICIENT_SCOPE)
