"""HTTP/SSE entry point (ADR D11, D9).

Serves the FastMCP app over streamable HTTP behind Traefik (TLS + Bearer). The
auth gate (transport/auth_middleware.py) runs BEFORE the tool body and turns
failures into JSON-RPC errors -32001..-32006 (ADR D8). A plain GET /healthz
returns the D9 payload without requiring auth (liveness probing).

FastMCP 3.x adaptation: a `fastmcp.server.middleware.Middleware` raising
`McpError` inside `on_call_tool` is surfaced by the MCP runtime as an
`isError` *tool result*, not a top-level JSON-RPC `error` frame — by MCP design
tool-execution failures are tool results. To honour the D8 contract that an
unauthenticated tool call returns a top-level JSON-RPC `error.code` in
-32001..-32006, the auth gate is implemented as a Starlette **ASGI** middleware
(`_AuthASGIMiddleware`) layered onto the streamable-HTTP app: it inspects the
JSON-RPC body, authenticates `tools/call` requests, and returns the JSON-RPC
error envelope on failure (otherwise replays the body to the MCP app with the
resolved Principal on the request scope). The MCP-level `AuthStampMiddleware`
binds that Principal to a request-scoped ContextVar so `run_tool` can hand each
delegate a per-request deps snapshot (actor + token scope).
`/healthz` and the MCP handshake (initialize, notifications) are never gated.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
from typing import Any

import anyio.to_thread
from fastmcp.server.middleware import Middleware, MiddlewareContext
from starlette.applications import Starlette
from starlette.middleware import Middleware as StarletteMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tubekit import __version__
from tubekit.config import Settings
from tubekit.process import harden_file_creation_mask
from tubekit.server import BuiltApp, build_app, health_payload, public_health_payload
from tubekit.transport.auth_middleware import AuthError, Principal, TokenAuthenticator
from tubekit.transport.ingest_endpoint import attach_ingest_routes
from tubekit.transport.request_principal import (
    RequestPrincipal,
    reset_request_principal,
    set_request_principal,
)

# Custom ASGI scope key the gate uses to hand the resolved Principal to the
# downstream MCP middleware. A plain dict key on the scope survives untouched
# through the ASGI stack to the FastMCP request context (audit #5).
PRINCIPAL_SCOPE_KEY = "tubekit.principal"


def _surface_authenticator(built: BuiltApp) -> TokenAuthenticator:
    """Return the single HTTP-surface TokenAuthenticator, creating it on first use.

    attach_http_surface and build_http_app both call this so the gate, the stamp
    middleware, and the ingest routes share ONE authenticator — hence one
    _SlidingWindow and one authenticate() per call (audit #5).
    """
    if built.http_authenticator is None:
        built.http_authenticator = TokenAuthenticator(built.ctx.deps.engine)
    return built.http_authenticator


class AuthStampMiddleware(Middleware):
    """Bind the resolved caller to the request context for tool calls (ADR D7).

    The hard auth decision (JSON-RPC -32001..-32006) AND the single authenticate()
    call are made by the ASGI gate below; the gate stashes the resolved Principal on
    the request scope. This MCP-level hook only reads it back and binds a
    RequestPrincipal — actor `http_token`/<token_id> plus the token's channel
    scope — to a ContextVar for the duration of the call; `run_tool` reads it to
    build a per-request deps snapshot (mutating the shared
    ServiceDeps raced between concurrently offloaded tool bodies, and
    `token_scope` gates authorization, not just audit attribution). It does NOT
    re-authenticate (that wrote a duplicate auth.token_used row and a second
    rate-limit hit, audit #5). When no Principal is on the scope (in-process
    client) it is a no-op.
    """

    async def on_call_tool(self, context: MiddlewareContext[Any], call_next: Any) -> Any:
        fastmcp_ctx = context.fastmcp_context
        request: Request | None = None
        if fastmcp_ctx is not None:
            request = getattr(fastmcp_ctx.request_context, "request", None)
        if request is not None:
            principal = request.scope.get(PRINCIPAL_SCOPE_KEY)
            if isinstance(principal, Principal):
                token = set_request_principal(
                    RequestPrincipal(
                        actor=("http_token", principal.token_id),
                        token_scope=principal.scope,
                    )
                )
                try:
                    return await call_next(context)
                finally:
                    reset_request_principal(token)
        return await call_next(context)


class _AuthASGIMiddleware:
    """ASGI gate that turns failed `tools/call` auth into JSON-RPC -32001..-32006.

    Only POST requests carrying a JSON-RPC `tools/call` are inspected; the MCP
    handshake (`initialize`, notifications), `tools/list`, and `GET /healthz`
    pass through untouched.
    """

    def __init__(
        self, app: ASGIApp, *, authenticator: TokenAuthenticator, max_body_bytes: int
    ) -> None:
        self._app = app
        self._authenticator = authenticator
        self._max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self._app(scope, receive, send)
            return

        # Reject oversized bodies BEFORE buffering them into memory (H1: pre-auth
        # memory-exhaustion DoS). An unauthenticated client reaching this gate
        # behind a TLS-only proxy must not be able to make us hold a multi-GB body
        # in RAM before authenticate() ever runs. Honour Content-Length when
        # present; otherwise enforce a running cap as the body streams, so a
        # chunked or Content-Length-lying client can't amplify memory either.
        declared = _declared_content_length(scope)
        if declared is not None and declared > self._max_body_bytes:
            await self._reject_too_large(scope, send)
            return

        chunks: list[bytes] = []
        total = 0
        more = True
        while more:
            message = await receive()
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self._max_body_bytes:
                await self._reject_too_large(scope, send)
                return
            chunks.append(chunk)
            more = bool(message.get("more_body", False))
        body = b"".join(chunks)

        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError:
            data = {}

        if isinstance(data, dict) and data.get("method") == "tools/call":
            # Off the event loop: the gate does blocking SQLite work (a SELECT,
            # an audit append and a last_used_at UPDATE — the writes can sit on
            # the writer lock up to busy_timeout). Run inline it stalls EVERY
            # in-flight request on this worker, /healthz and SSE streams
            # included, for up to 5s per contended call.
            error = await anyio.to_thread.run_sync(self._authenticate, scope, data)
            if error is not None:
                response = JSONResponse(error)
                await response(scope, receive, send)
                return

        sent = False

        async def replay() -> Message:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            # After the buffered body is replayed, delegate later reads to the
            # real channel. The Streamable HTTP transport calls receive() again
            # to watch for a client disconnect while streaming the SSE response;
            # fabricating a disconnect here aborts the stream mid-handshake.
            return await receive()

        await self._app(scope, replay, send)

    def _authenticate(self, scope: Scope, data: dict[str, Any]) -> dict[str, Any] | None:
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        client = scope.get("client")
        client_ip = _valid_ip_or_unknown(client[0] if client else None)
        # Normalize by TYPE, not by truthiness. These three fields come from an
        # unauthenticated client, and `or {}` only rescues falsy values: a
        # non-empty list `params` or a string `arguments` reached `.get` and
        # raised AttributeError right here — a 500 with a full traceback per
        # request, emitted BEFORE authenticate() and therefore outside both the
        # per-token rate limit and the audit chain. `channel` is coerced too
        # because it is stamped into the sealed append-only chain
        # (auth_middleware._audit -> append_event(channel_alias=...)), where a
        # client-controlled non-string would end up inside a row_hash. A
        # malformed body now falls through the typed denial path: -32001 with no
        # Bearer, -32005 when the token's scope does not cover the empty tool.
        raw_params = data.get("params")
        params = raw_params if isinstance(raw_params, dict) else {}
        raw_tool = params.get("name")
        tool = raw_tool if isinstance(raw_tool, str) else ""
        raw_arguments = params.get("arguments")
        raw_channel = raw_arguments.get("channel") if isinstance(raw_arguments, dict) else None
        channel = raw_channel if isinstance(raw_channel, str) else None
        try:
            principal = self._authenticator.authenticate(
                header=headers.get("authorization"),
                tool=tool,
                channel=channel,
                client_ip=client_ip,
            )
        except AuthError as exc:
            return {
                "jsonrpc": "2.0",
                "id": data.get("id"),
                "error": {"code": int(exc.code), "message": exc.message, "data": exc.data},
            }
        # Hand the resolved Principal to AuthStampMiddleware via the scope so it can
        # stamp the actor WITHOUT a second authenticate() (audit #5: that wrote a
        # duplicate audit row and a second rate-limit hit).
        scope[PRINCIPAL_SCOPE_KEY] = principal
        return None

    async def _reject_too_large(self, scope: Scope, send: Send) -> None:
        """Send a 413 JSON-RPC -32600 without buffering or reading further (H1)."""

        async def _empty_receive() -> Message:
            return {"type": "http.request", "body": b"", "more_body": False}

        response = JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32600,
                    "message": "Request body exceeds the maximum allowed size",
                },
            },
            status_code=413,
        )
        await response(scope, _empty_receive, send)


class _RedactIngestToken(logging.Filter):
    """Strip the one-time ingest token out of uvicorn's access log line (#8).

    `PUT /ingest/<token>` carries a bearer credential in the URL path, and
    uvicorn's default access logger writes the request line verbatim. In prod
    that reaches stdout and the json-file driver keeps 30 MB of it on the host,
    readable with `docker logs`, while the token is still live (default TTL one
    hour). A Bearer is still required alongside it, so this is defence in depth
    rather than a direct compromise — but a single-use secret landing in a log
    file defeats the point of making it single-use.

    Both protocol implementations log the same five positional args —
    `'%s - "%s %s HTTP/%s" %d'` with (client_addr, method, path, http_version,
    status) — so the path is `args[2]`. `args[1]` is the METHOD; rewriting that
    one, as an earlier proposal did, would redact nothing.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if (
            isinstance(args, tuple)
            and len(args) >= 3
            and isinstance(args[2], str)
            and args[2].startswith("/ingest/")
        ):
            record.args = (*args[:2], "/ingest/<redacted>", *args[3:])
        return True


def install_access_log_redaction() -> None:
    """Attach :class:`_RedactIngestToken` to the `uvicorn.access` logger.

    Call before `uvicorn.run`: it applies `logging.config.dictConfig` internally,
    which replaces a logger's handlers but leaves its *filters* in place, so the
    filter installed here survives and sees every access record. Idempotent.
    """
    logger = logging.getLogger("uvicorn.access")
    if any(isinstance(f, _RedactIngestToken) for f in logger.filters):
        return
    logger.addFilter(_RedactIngestToken())


def _valid_ip_or_unknown(value: str | None) -> str:
    """Return ``value`` if it parses as an IP address, else ``0.0.0.0``.

    With ``proxy_headers`` on (see :func:`_uvicorn_run_kwargs`), ``scope["client"]``
    is derived from a header the caller partly controls and is no longer
    guaranteed to be an address. ``audit.events.auth_token_used`` hands it to
    ``_ip_slash24``, which raises ValueError on malformed input by design (the
    full IP is PII and must never be stored raw), and the gate below only
    catches ``AuthError`` — so a non-address surfaced as a 500 with no audit row
    written at all. Degrading to the same sentinel used when the peer is unknown
    keeps the denial typed and the row intact.
    """
    if not value:
        return "0.0.0.0"
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return "0.0.0.0"
    return value


def _declared_content_length(scope: Scope) -> int | None:
    """Return the request Content-Length as an int, or None if absent/unparseable."""
    for key, value in scope.get("headers", []):
        if key.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


def attach_http_surface(built: BuiltApp) -> None:
    """Attach /healthz and the actor-stamp MCP middleware to a built FastMCP app.

    Extracted so both `main`, the unit healthz test, and the integration auth
    test can wire identical behaviour onto the same app instance. The hard JSON-RPC
    auth gate is layered at the ASGI level by :func:`build_http_app`.
    """

    # Create the single shared authenticator before wiring the routes that use it.
    authenticator = _surface_authenticator(built)

    @built.mcp.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> JSONResponse:
        """Liveness for anyone; the D9 detail only for a valid Bearer (#7).

        The full payload names every managed channel and when each OAuth grant
        expires. Served anonymously that is the identity of every project on the
        box, a dictionary of valid `channel` values to probe the auth gate with,
        and the window in which each credential is re-consented.

        A failed credential DEGRADES to the public subset instead of returning
        401: the container HEALTHCHECK reads only the status code, so refusing
        would mark a healthy container unhealthy. `tubekit.health` is the tool
        this route mirrors, so scope is checked against it, and the per-channel
        detail is then narrowed to the token's own channels — a tenant's token
        must not enumerate the other tenants.
        """
        client = request.client
        try:
            # meter=False: a monitor's poll must not consume the token's
            # rate-limit window, append an auth.token_used row per poll, or bump
            # last_used_at — checks yes, side effects no. Off the event loop:
            # authenticate() does blocking SQLite reads (and writes on failure
            # outcomes), and the gate must not stall in-flight SSE streams.
            principal = await anyio.to_thread.run_sync(
                lambda: authenticator.authenticate(
                    header=request.headers.get("authorization"),
                    tool="tubekit.health",
                    channel=None,
                    client_ip=_valid_ip_or_unknown(client.host if client else None),
                    meter=False,
                )
            )
        except AuthError:
            return JSONResponse(public_health_payload(built))
        return JSONResponse(
            health_payload(built, allowed_channels=principal.scope.allowed_channels)
        )

    built.mcp.add_middleware(AuthStampMiddleware())
    attach_ingest_routes(built)


def _http_app_kwargs(settings: Settings) -> dict[str, Any]:
    """Extra ``FastMCP.http_app`` kwargs that enable MCP streamable-HTTP
    resumability.

    Off by default (returns ``{}``) so the transport is byte-for-byte unchanged
    until an operator opts in. When ``http_sse_resumable`` is set, an in-memory
    ``EventStore`` is wired so a dropped SSE stream can be *resumed* — the client
    reconnects with ``Last-Event-ID`` and the server replays missed events — and a
    ``retry_interval`` is advertised so the client knows when to reconnect.
    ``retry_interval`` is a no-op without an event store (MCP SDK contract), so the
    flag wires the two together. This is the *recovery* half of #8; *preventing*
    the drop is a Traefik idle-timeout raise on the MCP router (oracle-server
    infra), the same axis as the confirmed 60s timeout on ``/ingest``.

    The ``fastmcp.server.event_store`` import is deferred to the opted-in branch so
    the (transitive ``key_value``) dependency is only paid when resumability is on.
    """
    if not settings.http_sse_resumable:
        return {}
    from fastmcp.server.event_store import EventStore

    return {
        "event_store": EventStore(),
        "retry_interval": settings.http_sse_retry_interval_ms,
    }


def build_http_app(built: BuiltApp) -> Starlette:
    """Build the streamable-HTTP ASGI app with the Bearer auth gate layered on.

    Adds :class:`_AuthASGIMiddleware` so unauthenticated `tools/call` requests
    receive a top-level JSON-RPC error (-32001..-32006) per ADR D8. The gate shares
    the surface-wide authenticator (audit #5) so its rate-limit window and audit
    rows coincide with the stamp middleware and the ingest routes. When opted in,
    :func:`_http_app_kwargs` also enables SSE resumability.
    """
    return built.mcp.http_app(
        middleware=[
            StarletteMiddleware(
                _AuthASGIMiddleware,
                authenticator=_surface_authenticator(built),
                max_body_bytes=built.ctx.settings.http_max_jsonrpc_body,
            )
        ],
        **_http_app_kwargs(built.ctx.settings),
    )


def _uvicorn_run_kwargs(settings: Settings, *, host: str, port: int) -> dict[str, Any]:
    """Build the keyword arguments for ``uvicorn.run`` from settings.

    Pure (no I/O) so it is unit-testable without starting a server (audit #10).
    Defaults mirror uvicorn's own: ``timeout_keep_alive`` 5s, no concurrency cap,
    no graceful-shutdown timeout — so exposing the knobs changes nothing until an
    operator sets ``TUBEKIT_HTTP_*``. Raising the keepalive lets long
    SSE/streamable-HTTP sessions survive without a code change.
    """
    kwargs: dict[str, Any] = {
        "host": host,
        "port": port,
        "timeout_keep_alive": settings.http_keepalive_timeout,
        "limit_concurrency": settings.http_limit_concurrency,
        "timeout_graceful_shutdown": settings.http_graceful_shutdown_timeout,
    }
    # Only present when an operator names the reverse proxy, so a deployment
    # without one keeps uvicorn's defaults byte-for-byte. Once set, uvicorn's
    # ProxyHeadersMiddleware trusts that peer's X-Forwarded-*, which restores
    # BOTH the caller's real IP into scope["client"] — the value sealed into
    # every audit row (#5) — and the https scheme, so absolute redirects stop
    # leaving in clear text (#11). Settings rejects '*' outright.
    if settings.http_forwarded_allow_ips is not None:
        kwargs["proxy_headers"] = True
        kwargs["forwarded_allow_ips"] = settings.http_forwarded_allow_ips
    return kwargs


def main(argv: list[str] | None = None) -> int:
    harden_file_creation_mask()
    parser = argparse.ArgumentParser(prog="tubekit-mcp-http")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--channels", default=None, help="path to channels registry file")
    args = parser.parse_args(argv)
    if args.version:
        print(f"tubekit-mcp-http {__version__}")
        return 0

    settings = Settings()
    built = build_app(
        settings, actor_type="http_token", actor_id="pending", channels_path=args.channels
    )
    attach_http_surface(built)
    app = build_http_app(built)
    import uvicorn

    # Before uvicorn.run: its internal dictConfig keeps existing filters (#8).
    install_access_log_redaction()
    uvicorn.run(app, **_uvicorn_run_kwargs(settings, host=args.host, port=args.port))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
