"""structlog configuration with OTel trace correlation (ADR D9)."""

from __future__ import annotations

import logging
import sys
from collections.abc import MutableMapping
from typing import IO, Any, TextIO, cast

import structlog
from opentelemetry import trace

from tubekit.config import Settings


def _inject_trace_context(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    span = trace.get_current_span()
    ctx = span.get_span_context() if span else None
    if ctx is not None and ctx.is_valid:
        event_dict["trace_id"] = f"{ctx.trace_id:032x}"
        event_dict["span_id"] = f"{ctx.span_id:016x}"
    return event_dict


def configure_logging(settings: Settings, stream: IO[str] | None = None) -> None:
    # stderr, never stdout: the stdio transport speaks JSON-RPC over stdout,
    # and one interleaved log line breaks the client's frame parse.
    out = stream or sys.stderr
    logging.basicConfig(
        level=getattr(logging, settings.log_level),
        stream=out,
        format="%(message)s",
        force=True,
    )

    if settings.log_format == "json":
        renderer: structlog.types.Processor = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, settings.log_level)),
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            _inject_trace_context,
            renderer,
        ],
        logger_factory=structlog.PrintLoggerFactory(file=cast("TextIO", out)),
        cache_logger_on_first_use=False,
    )
