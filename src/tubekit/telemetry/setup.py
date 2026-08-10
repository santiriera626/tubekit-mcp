"""OpenTelemetry tracer configuration (ADR D9).

Spans are scrubbed at the exporter boundary by `RedactingSpanProcessor`, which
re-applies `safe_attrs.redact` to every span's attributes before they leave the
process. Errors are upsampled to 1.0 via a sampler that always keeps spans
carrying the `tubekit.error.code` attribute, delegating everything else to a
ratio sampler.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter
from opentelemetry.sdk.trace.sampling import (
    ALWAYS_ON,
    Decision,
    ParentBased,
    Sampler,
    SamplingResult,
    TraceIdRatioBased,
)
from opentelemetry.trace import Link, SpanKind, TraceState
from opentelemetry.util.types import Attributes

from tubekit import __version__
from tubekit.config import Settings
from tubekit.telemetry.safe_attrs import redact


class _ErrorUpsamplingSampler(Sampler):
    """Delegate to a ratio sampler, but always sample when the caller hints error.

    A span hints error by carrying the attribute `tubekit.error.code` at start.
    Tools set this attribute on the root span before sampling-relevant children
    are created, satisfying ADR D9 "errors are always upsampled to 1.0".
    """

    def __init__(self, ratio: float) -> None:
        self._delegate = ParentBased(root=TraceIdRatioBased(ratio))

    def should_sample(
        self,
        parent_context: Context | None,
        trace_id: int,
        name: str,
        kind: SpanKind | None = None,
        attributes: Attributes | None = None,
        links: Sequence[Link] | None = None,
        trace_state: TraceState | None = None,
    ) -> SamplingResult:
        if attributes and "tubekit.error.code" in attributes:
            return SamplingResult(Decision.RECORD_AND_SAMPLE, attributes, trace_state)
        return self._delegate.should_sample(
            parent_context, trace_id, name, kind, attributes, links, trace_state
        )

    def get_description(self) -> str:
        delegate_desc: str = self._delegate.get_description()  # type: ignore[no-untyped-call]
        return f"ErrorUpsampling({delegate_desc})"


class RedactingSpanProcessor(SpanProcessor):
    """A processor that redacts attributes immediately before export."""

    def __init__(self, exporter: SpanExporter) -> None:
        self._exporter = exporter

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        return None

    def on_end(self, span: ReadableSpan) -> None:
        safe = redact(dict(span.attributes or {}))
        # ReadableSpan is immutable; rebind the private attribute map for export.
        object.__setattr__(span, "_attributes", safe)
        self._exporter.export((span,))

    def shutdown(self) -> None:
        self._exporter.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True


def configure_tracing(settings: Settings) -> TracerProvider:
    """Configure and register a TracerProvider. Returns it for inspection in tests."""
    resource = Resource.create(
        {
            "service.name": settings.otel_service_name,
            "service.version": __version__,
            "service.instance.id": str(uuid.uuid4()),
            "deployment.environment": settings.env,
        }
    )
    sampler: Sampler = (
        ALWAYS_ON
        if settings.otel_sampling_ratio >= 1.0
        else _ErrorUpsamplingSampler(settings.otel_sampling_ratio)
    )
    provider = TracerProvider(resource=resource, sampler=sampler)

    if settings.otlp_endpoint:
        exporter = OTLPSpanExporter(endpoint=settings.otlp_endpoint, insecure=True)
        # Redaction must precede export; per-span export is acceptable for the
        # demo's volume (the OTLP gRPC layer batches connections internally).
        provider.add_span_processor(RedactingSpanProcessor(exporter))

    trace.set_tracer_provider(provider)
    return provider


__all__ = ["RedactingSpanProcessor", "configure_tracing"]
