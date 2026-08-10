"""Unit tests for run_tool's execution scaffolding (tools/_context.py).

Focus: the delegate must run OFF the event-loop thread so a blocking service call
(sha256 of a multi-GB file, blocking googleapiclient upload, SQLite write) cannot freeze
the single uvicorn event loop. Regression for audit finding #1 (2026-06-15).
"""

from __future__ import annotations

import threading
from typing import Any, cast

import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult

from tubekit.channels.registry import ChannelRegistry
from tubekit.config import Settings
from tubekit.models.envelope import ToolResultFailure, ToolResultSuccess
from tubekit.services.deps import ServiceDeps
from tubekit.telemetry.metrics import Metrics
from tubekit.tools._context import AppContext, run_tool
from tubekit.tools._envelope import ValidationError, to_failure


class _FakeCounter:
    def add(self, *args: Any, **kwargs: Any) -> None: ...


class _FakeHistogram:
    def record(self, *args: Any, **kwargs: Any) -> None: ...


class _FakeMetrics:
    def __init__(self) -> None:
        self.tool_calls_total = _FakeCounter()
        self.tool_duration_seconds = _FakeHistogram()


class _CapturingExporter(SpanExporter):
    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []

    def export(self, spans):  # type: ignore[no-untyped-def]
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def _ctx() -> AppContext:
    # Only ctx.metrics is exercised when channel is None; the rest are unused.
    return AppContext(
        settings=cast(Settings, None),
        registry=cast(ChannelRegistry, None),
        deps=cast(ServiceDeps, None),
        metrics=cast(Metrics, _FakeMetrics()),
    )


@pytest.mark.asyncio
async def test_run_tool_runs_delegate_off_the_event_loop_thread() -> None:
    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    def _delegate(_deps: ServiceDeps) -> ToolResultSuccess:
        seen["thread"] = threading.get_ident()
        return ToolResultSuccess(data={"ok": True})

    result = await run_tool(_ctx(), tool="t", channel=None, delegate=_delegate)

    assert isinstance(result, ToolResultSuccess)
    assert seen["thread"] != loop_thread, "delegate ran on the event-loop thread (blocking)"


@pytest.mark.asyncio
async def test_run_tool_does_not_block_concurrent_tasks() -> None:
    """A blocking delegate must not stall a concurrent coroutine on the same loop."""
    release = threading.Event()
    progressed = False

    def _blocking_delegate(_deps: ServiceDeps) -> ToolResultSuccess:
        # Blocks until the concurrent coroutine signals — only possible if the loop
        # is free to run that coroutine (i.e. the delegate is off-loop).
        assert release.wait(timeout=5.0), "event loop was blocked; release never set"
        return ToolResultSuccess(data={"ok": True})

    async def _concurrent() -> None:
        nonlocal progressed
        progressed = True
        release.set()

    import anyio

    async with anyio.create_task_group() as tg:
        tg.start_soon(_concurrent)
        result = await run_tool(_ctx(), tool="t", channel=None, delegate=_blocking_delegate)

    assert progressed
    assert isinstance(result, ToolResultSuccess)


@pytest.mark.asyncio
async def test_run_tool_tags_error_layer_tool_on_service_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service-returned ToolResultFailure must be tagged tubekit.error.layer="tool".

    ADR D8/D9 document the attribute domain as {middleware, tool}; the run_tool
    wrapper's own docstring promises "tool". Emitting "service" here was a drift
    outside that set. Regression for audit finding #24 (2026-06-15).
    """
    captor = _CapturingExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(captor))
    monkeypatch.setattr("tubekit.tools._context._tracer", provider.get_tracer("test"))

    def _delegate(_deps: ServiceDeps) -> ToolResultFailure:
        return to_failure(ValidationError(message="bad", details={"field": "x"}))

    result = await run_tool(_ctx(), tool="t", channel=None, delegate=_delegate)
    provider.force_flush()

    assert isinstance(result, ToolResultFailure)
    attrs = dict(captor.spans[0].attributes or {})
    assert attrs["tubekit.error.layer"] == "tool"


@pytest.mark.asyncio
async def test_unmapped_exception_is_not_counted_as_a_successful_call() -> None:
    """An exception `to_tool_error` refuses to map must not be metered as "ok".

    `to_tool_error` ends in `raise exc` for anything outside the mapped domain
    (services/errors.py), so `failure = to_failure(exc)` re-raises from inside
    run_tool's own `except` and the assignment on the next line never runs. The
    `finally` then recorded `tool_calls_total{outcome="ok"}` for a call that
    reached the client as a JSON-RPC -32603 — the one outcome an operator most
    needs to see was the one the dashboard swore never happened.
    """
    recorded: list[dict[str, str]] = []

    class _RecordingCounter:
        def add(self, _amount: int, attrs: dict[str, str]) -> None:
            recorded.append(attrs)

    ctx = _ctx()
    ctx.metrics.tool_calls_total = _RecordingCounter()  # type: ignore[assignment]

    def _delegate(_deps: ServiceDeps) -> ToolResultSuccess:
        raise RuntimeError("upstream library blew up in a way we never mapped")

    with pytest.raises(RuntimeError):
        await run_tool(ctx, tool="t", channel=None, delegate=_delegate)

    assert recorded, "the finally block must still meter the call"
    assert recorded[0]["outcome"] != "ok"
    assert recorded[0]["outcome"] == "internal_error"


@pytest.mark.asyncio
async def test_quota_warning_is_lifted_out_of_data_into_the_envelope_field() -> None:
    """Seam 12's tool-side half: `_quota_warning` is an internal transport key.

    Ten services stash the ledger's warning under that key and run_tool moves it
    to the envelope's own field. Both halves must agree on the spelling, so this
    pins the tool side — otherwise a rename leaks the raw key to the client and
    the whole suite stays green.
    """
    warning = {"remaining": 120, "threshold": 0.9}

    def _delegate(_deps: ServiceDeps) -> ToolResultSuccess:
        return ToolResultSuccess(data={"items": [], "_quota_warning": warning})

    result = await run_tool(_ctx(), tool="t", channel=None, delegate=_delegate)

    assert isinstance(result, ToolResultSuccess)
    assert result.quota_warning == warning
    assert "_quota_warning" not in result.data


@pytest.mark.asyncio
async def test_success_without_a_quota_warning_leaves_the_envelope_field_unset() -> None:
    def _delegate(_deps: ServiceDeps) -> ToolResultSuccess:
        return ToolResultSuccess(data={"items": []})

    result = await run_tool(_ctx(), tool="t", channel=None, delegate=_delegate)

    assert isinstance(result, ToolResultSuccess)
    assert result.quota_warning is None
