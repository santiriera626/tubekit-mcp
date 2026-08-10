from __future__ import annotations

from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from tubekit.telemetry.safe_attrs import REDACTED
from tubekit.telemetry.setup import RedactingSpanProcessor


class _CapturingExporter(SpanExporter):
    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []

    def export(self, spans):  # type: ignore[no-untyped-def]
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        return None


def test_span_attributes_are_redacted_before_export() -> None:
    captor = _CapturingExporter()
    provider = TracerProvider()
    provider.add_span_processor(RedactingSpanProcessor(captor))
    tracer = provider.get_tracer("test")

    with tracer.start_as_current_span("tool.upload_video") as span:
        span.set_attribute("tubekit.tool", "upload_video")
        span.set_attribute("authorization", "Bearer tk_secret")
        span.set_attribute("refresh_token", "1//leak")
        span.set_attribute("tubekit.token.id", "01J5SAFE")

    provider.force_flush()
    exported = captor.spans[0]
    attrs = dict(exported.attributes or {})
    assert attrs["tubekit.tool"] == "upload_video"
    assert attrs["authorization"] == REDACTED
    assert attrs["refresh_token"] == REDACTED
    assert attrs["tubekit.token.id"] == "01J5SAFE"
