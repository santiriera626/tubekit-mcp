from __future__ import annotations

import json
import logging
import sys
from io import StringIO

import pytest
import structlog
from opentelemetry import trace

from tubekit.config import Settings
from tubekit.telemetry.log_config import configure_logging
from tubekit.telemetry.setup import configure_tracing


def test_default_stream_is_stderr_never_stdout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The stdio transport speaks JSON-RPC over stdout: a single log line
    # interleaved with a response frame breaks the client's message parse and
    # kills the session. The protocol owns stdout; logs default to stderr.
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    fake_out, fake_err = StringIO(), StringIO()
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stderr", fake_err)
    configure_logging(Settings())

    structlog.get_logger().info("tool_call_ok", tool="tubekit.health")
    logging.getLogger("google.auth").warning("root logger record")

    assert fake_out.getvalue() == ""
    lines = fake_err.getvalue().splitlines()
    assert any("tool_call_ok" in line for line in lines)
    assert any("root logger record" in line for line in lines)


def test_log_record_injects_trace_and_span_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    settings = Settings()
    configure_tracing(settings)
    sink = StringIO()
    configure_logging(settings, stream=sink)
    logger = structlog.get_logger()

    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("test_span"):
        logger.info("hello", channel="alpha")

    line = sink.getvalue().splitlines()[-1]
    record = json.loads(line)
    assert record["event"] == "hello"
    assert record["channel"] == "alpha"
    assert "trace_id" in record
    assert "span_id" in record
    assert len(record["trace_id"]) == 32
    assert len(record["span_id"]) == 16
