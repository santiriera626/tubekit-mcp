"""Shared tool-call scaffolding (ADR D8, D9).

`AppContext` is the dependency bundle built once by `server.py` (the composition
root) and shared by every tool. `run_tool` gives every tool an identical,
instrumented body: open the `tool.<name>` root span, set the common span
attributes, run the delegate, serialise the result as `ToolResult`, map domain
errors to `ToolResultFailure`, record metrics, and tag errors with
`tubekit.error.layer="tool"`.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import anyio.to_thread
import structlog
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from tubekit.channels.registry import ChannelRegistry
from tubekit.config import Settings
from tubekit.models.envelope import ToolResult, ToolResultFailure, ToolResultSuccess
from tubekit.services.deps import ServiceDeps
from tubekit.telemetry.metrics import Metrics
from tubekit.tools._envelope import to_failure
from tubekit.transport.request_principal import current_request_principal

_log = structlog.get_logger("tubekit.tools")
_tracer = trace.get_tracer("tubekit")

# Deliberately OUTSIDE the ErrorCode domain: an exception `to_tool_error` refuses
# to map has no envelope and never reaches the client as a tubekit error code —
# it surfaces as a JSON-RPC -32603. Metric consumers must not assume every
# `outcome` is either an ErrorCode value or "ok".
_OUTCOME_INTERNAL = "internal_error"


@dataclass
class AppContext:
    settings: Settings
    registry: ChannelRegistry
    deps: ServiceDeps
    metrics: Metrics


async def run_tool(
    ctx: AppContext,
    *,
    tool: str,
    channel: str | None,
    delegate: Callable[[ServiceDeps], ToolResult | Awaitable[ToolResult]],
) -> ToolResult:
    """Execute `delegate` inside the tool.<name> root span with full telemetry.

    Per Plan 00 Seam 9 the delegate (a `services.<tool>.run_*`) returns a
    `ToolResult`, not a `dict`. Per Seam 12, when it returns a `ToolResultSuccess`
    carrying a `_quota_warning` key in `data`, lift that into the envelope's
    `quota_warning` field. The `except`→`to_failure` path is the last-resort
    mapper for any domain error a service let propagate.

    The delegate receives the ServiceDeps to run against: when the transport
    bound a RequestPrincipal to the current context (HTTP, AuthStampMiddleware),
    that is a per-request `dataclasses.replace` snapshot carrying the caller's
    actor and token scope — never the shared mutable deps, whose stamping raced
    between concurrently offloaded tool bodies and leaked one caller's scope
    into another's channel filter (ADR §3.10). The snapshot is
    taken HERE, before the worker-thread offload, so a concurrent request
    cannot interleave between resolution and read.
    """
    started = time.perf_counter()
    outcome = "ok"
    channel_id = ""
    if channel is not None:
        try:
            channel_id = ctx.registry.resolve(channel).channel_id
        except Exception:
            channel_id = ""

    with _tracer.start_as_current_span(f"tool.{tool}") as span:
        span.set_attribute("tubekit.tool", tool)
        if channel is not None:
            span.set_attribute("tubekit.channel.alias", channel)
        if channel_id:
            span.set_attribute("tubekit.channel.id", channel_id)
        try:
            principal = current_request_principal()
            deps = (
                ctx.deps
                if principal is None
                else replace(ctx.deps, actor=principal.actor, token_scope=principal.token_scope)
            )
            # The delegate (a synchronous services.<tool>.run_*) performs blocking I/O:
            # SQLite writes, full-file sha256, and blocking googleapiclient transfers.
            # On the HTTP transport that runs on a single uvicorn event loop, so it MUST
            # be offloaded to a worker thread or one large upload freezes /healthz, the
            # auth gate and every other call (audit finding #1). anyio copies the current
            # context (incl. the active OTel span) into the worker thread, so nested
            # upstream spans stay children of tool.<name>.
            raw = await anyio.to_thread.run_sync(delegate, deps)
            result: ToolResult = await raw if inspect.isawaitable(raw) else raw
            if isinstance(result, ToolResultSuccess):
                warning = result.data.pop("_quota_warning", None)
                if warning is not None:
                    result = result.model_copy(update={"quota_warning": warning})
                _log.info("tool_call_ok", tool=tool, channel=channel)
            else:
                outcome = result.error.code.value
                span.set_attribute("tubekit.error.code", outcome)
                # The tool wrapper is the single layer that tags tool-call outcomes;
                # the domain (ErrorCode) is already on error.code. ADR D8/D9 fix the
                # attribute domain at {middleware, tool} (audit #24), so a
                # service-mapped failure is still tagged "tool" here, never "service".
                span.set_attribute("tubekit.error.layer", "tool")
                span.set_status(Status(StatusCode.ERROR, result.error.message))
                _log.warning("tool_call_failed", tool=tool, channel=channel, error_code=outcome)
            return result
        except Exception as exc:
            # Set FIRST, before anything that can raise. `to_failure` re-raises
            # whatever it refuses to map (services/errors.py), so the assignment
            # below never ran for those and the `finally` metered a -32603 as
            # outcome="ok" — the one outcome an operator most needs to see was
            # the one the dashboard swore never happened.
            outcome = _OUTCOME_INTERNAL
            try:
                failure: ToolResultFailure = to_failure(exc)
            except Exception:
                span.set_attribute("tubekit.error.code", _OUTCOME_INTERNAL)
                span.set_attribute("tubekit.error.layer", "tool")
                _log.error(
                    "tool_call_internal_error", tool=tool, channel=channel, exc_info=True
                )
                # No record_exception/set_status here: leaving the `with` block by
                # exception makes start_as_current_span do both itself.
                raise
            outcome = failure.error.code.value
            span.set_attribute("tubekit.error.code", outcome)
            span.set_attribute("tubekit.error.layer", "tool")
            span.set_status(Status(StatusCode.ERROR, failure.error.message))
            span.record_exception(exc)
            _log.warning("tool_call_failed", tool=tool, channel=channel, error_code=outcome)
            return failure
        finally:
            elapsed = time.perf_counter() - started
            ctx.metrics.tool_calls_total.add(
                1, {"tool": tool, "channel": channel or "-", "outcome": outcome}
            )
            ctx.metrics.tool_duration_seconds.record(elapsed, {"tool": tool})
