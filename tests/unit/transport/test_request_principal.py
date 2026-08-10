"""Per-request principal passing (ADR §3.10).

AuthStampMiddleware used to stamp ``actor``/``token_scope`` onto the SHARED
mutable ServiceDeps, and run_tool offloads delegates to worker threads — so a
concurrent request could restamp between one call's stamp and its read. For
``actor`` that was audit misattribution; for ``token_scope`` it gates
AUTHORIZATION (the portfolio channel filter), so the race is a potential
cross-channel read. Contract under test: every in-flight tool call observes
exactly its own principal, and the shared deps are never mutated.

The delegates here accept an optional ``deps`` argument and fall back to the
shared ``ctx.deps`` closure — mirroring how the real tools read the stamped
shared deps before the fix — so the race test demonstrates the actual bleed
against the pre-fix code, and the per-request snapshot after it.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any, cast

import anyio
import pytest

from tubekit.models.cfg import TokenScope
from tubekit.models.envelope import ToolResultSuccess
from tubekit.services.deps import ServiceDeps
from tubekit.tools._context import AppContext, run_tool
from tubekit.transport.auth_middleware import Principal
from tubekit.transport.http_main import PRINCIPAL_SCOPE_KEY, AuthStampMiddleware


class _FakeCounter:
    def add(self, *args: Any, **kwargs: Any) -> None: ...


class _FakeHistogram:
    def record(self, *args: Any, **kwargs: Any) -> None: ...


class _FakeMetrics:
    def __init__(self) -> None:
        self.tool_calls_total = _FakeCounter()
        self.tool_duration_seconds = _FakeHistogram()


def _min_deps() -> ServiceDeps:
    """Structurally complete ServiceDeps; only actor/token_scope are read here."""
    none = cast(Any, None)
    return ServiceDeps(
        engine=none,
        registry=none,
        token_store=none,
        youtube_for=none,
        analytics_for=none,
        credentials_for=none,
        compliance_registry=none,
        actor=("stdio", "local"),
        upload=none,
        compliance=none,
        thumbnail=none,
        metadata=none,
        status=none,
        analytics_service=none,
        listing=none,
        ingest=none,
        preflight=none,
        channel_report=none,
        video_report=none,
        portfolio_report=none,
        comments=none,
        playlists=none,
    )


def _app_ctx(deps: ServiceDeps) -> AppContext:
    return AppContext(
        settings=cast(Any, None),
        registry=cast(Any, None),
        deps=deps,
        metrics=cast(Any, _FakeMetrics()),
    )


def _stamp_middleware() -> AuthStampMiddleware:
    """Construct the middleware under test (isolated so a constructor change
    during the fix touches one line, not the behavioural assertions)."""
    return AuthStampMiddleware()


def _mw_context(principal: Principal) -> Any:
    """Fake MiddlewareContext: the ASGI gate hands the Principal to the stamp
    middleware via the request scope (PRINCIPAL_SCOPE_KEY)."""
    request = SimpleNamespace(scope={PRINCIPAL_SCOPE_KEY: principal})
    return SimpleNamespace(
        fastmcp_context=SimpleNamespace(request_context=SimpleNamespace(request=request))
    )


def _observed(result: Any) -> dict[str, Any]:
    assert isinstance(result, ToolResultSuccess), f"tool call failed: {result!r}"
    return result.data


@pytest.mark.asyncio
async def test_concurrent_calls_do_not_bleed_token_scope() -> None:
    """Call A (channel-scoped token) overlaps call B (wildcard token): A must
    observe ITS scope even though B stamped while A sat in the worker thread."""
    shared = _min_deps()
    ctx = _app_ctx(shared)
    mw = _stamp_middleware()

    scope_a = TokenScope(allowed_channels=["alpha"], allowed_tools=["*"])
    scope_b = TokenScope(allowed_channels=["*"], allowed_tools=["*"])
    principal_a = Principal(token_id="tok-a", scope=scope_a)
    principal_b = Principal(token_id="tok-b", scope=scope_b)

    a_started = threading.Event()  # A's delegate is inside the worker thread
    a_release = threading.Event()  # B has completed; let A read its scope

    def _service(deps: ServiceDeps | None = None) -> ToolResultSuccess:
        # Fallback to the shared deps mirrors the pre-fix tools' behaviour.
        observed = deps if deps is not None else shared
        return ToolResultSuccess(
            data={
                "channels": (
                    observed.token_scope.allowed_channels if observed.token_scope else None
                ),
                "actor": list(observed.actor),
            }
        )

    def _service_a(deps: ServiceDeps | None = None) -> ToolResultSuccess:
        a_started.set()
        assert a_release.wait(timeout=5.0), "call B never released call A"
        return _service(deps)

    results: dict[str, Any] = {}
    a_finished = anyio.Event()

    async def _call(name: str, principal: Principal, delegate: Any) -> None:
        results[name] = await mw.on_call_tool(
            _mw_context(principal),
            lambda _c: run_tool(
                ctx, tool="get_portfolio_report", channel=None, delegate=delegate
            ),
        )
        if name == "a":
            a_finished.set()

    async with anyio.create_task_group() as tg:
        tg.start_soon(_call, "a", principal_a, _service_a)
        # Wait until A is blocked inside the worker thread (or failed early).
        while not (a_started.is_set() or a_finished.is_set()):
            await anyio.sleep(0.01)
        # B runs its FULL cycle (stamp + read) while A is still in flight.
        await _call("b", principal_b, _service)
        a_release.set()

    assert _observed(results["b"])["channels"] == ["*"]
    assert _observed(results["b"])["actor"] == ["http_token", "tok-b"]
    # The bug: A read B's wildcard scope (cross-channel widening) and B's actor.
    assert _observed(results["a"])["channels"] == ["alpha"]
    assert _observed(results["a"])["actor"] == ["http_token", "tok-a"]


@pytest.mark.asyncio
async def test_principal_call_leaves_shared_deps_unmutated() -> None:
    """A single authenticated call sees its principal on the deps handed to the
    delegate, while the shared ServiceDeps keeps its process-wide identity."""
    shared = _min_deps()
    ctx = _app_ctx(shared)
    mw = _stamp_middleware()
    scope = TokenScope(allowed_channels=["alpha"], allowed_tools=["*"])

    def _service(deps: ServiceDeps | None = None) -> ToolResultSuccess:
        observed = deps if deps is not None else shared
        return ToolResultSuccess(
            data={
                "channels": (
                    observed.token_scope.allowed_channels if observed.token_scope else None
                ),
                "actor": list(observed.actor),
            }
        )

    result = await mw.on_call_tool(
        _mw_context(Principal(token_id="tok-a", scope=scope)),
        lambda _c: run_tool(ctx, tool="t", channel=None, delegate=_service),
    )

    assert _observed(result)["channels"] == ["alpha"]
    assert _observed(result)["actor"] == ["http_token", "tok-a"]
    assert shared.actor == ("stdio", "local"), "shared deps.actor was mutated"
    assert shared.token_scope is None, "shared deps.token_scope was mutated"


@pytest.mark.asyncio
async def test_run_tool_without_principal_hands_shared_deps_unchanged() -> None:
    """In-process callers (stdio CLI) have no HTTP principal: the delegate must
    receive the composition-root deps themselves, actor and scope untouched."""
    shared = _min_deps()
    seen: dict[str, Any] = {}

    def _service(deps: ServiceDeps | None = None) -> ToolResultSuccess:
        seen["deps"] = deps
        return ToolResultSuccess(data={})

    result = await run_tool(_app_ctx(shared), tool="t", channel=None, delegate=_service)

    assert isinstance(result, ToolResultSuccess)
    assert seen["deps"] is shared
