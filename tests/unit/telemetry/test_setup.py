from __future__ import annotations

import pytest
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import Decision

from tubekit.config import Settings
from tubekit.telemetry.setup import (
    RedactingSpanProcessor,
    _ErrorUpsamplingSampler,
    configure_tracing,
)


def test_configure_tracing_without_endpoint_returns_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    settings = Settings()
    provider = configure_tracing(settings)
    # Use the public attribute to confirm no real exporter was registered:
    assert provider.__class__.__name__ in {"TracerProvider", "ProxyTracerProvider"}
    # And the resource attributes are populated:
    attrs = dict(provider.resource.attributes)  # type: ignore[attr-defined]
    assert attrs["service.name"] == "tubekit-mcp"
    assert attrs["deployment.environment"] == "dev"


def test_configure_tracing_with_endpoint_registers_otlp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TUBEKIT_OTLP_ENDPOINT", "http://localhost:4317")
    settings = Settings()
    provider = configure_tracing(settings)
    # We don't actually export here — just confirm a span processor was added.
    procs = provider._active_span_processor._span_processors  # type: ignore[attr-defined]
    assert len(procs) >= 1


def test_otlp_endpoint_registers_a_redacting_span_processor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Guard: a regression to a plain BatchSpanProcessor would ship unredacted spans and
    # still pass the len>=1 check above. Assert the boundary processor is the redactor
    # (audit finding #8).
    monkeypatch.setenv("TUBEKIT_OTLP_ENDPOINT", "http://localhost:4317")
    provider = configure_tracing(Settings())
    procs = provider._active_span_processor._span_processors  # type: ignore[attr-defined]
    assert any(isinstance(p, RedactingSpanProcessor) for p in procs)


def test_redacting_processor_scrubs_secret_attributes_before_export() -> None:
    # End-to-end: a span carrying a secret-shaped attribute is redacted at on_end, before
    # the exporter ever sees it; non-sensitive attributes pass through (audit finding #8).
    captured: list[object] = []

    class _CapturingExporter(SpanExporter):
        def export(self, spans: object) -> SpanExportResult:
            captured.extend(spans)  # type: ignore[arg-type]
            return SpanExportResult.SUCCESS

        def shutdown(self) -> None:
            return None

    class _FakeSpan:
        def __init__(self, attrs: dict[str, object]) -> None:
            self._attributes = attrs

        @property
        def attributes(self) -> dict[str, object]:
            return self._attributes

    proc = RedactingSpanProcessor(_CapturingExporter())
    proc.on_end(
        _FakeSpan({"tubekit.refresh_token": "1//secret", "tubekit.tool": "upload_video"})  # type: ignore[arg-type]
    )
    assert len(captured) == 1
    exported = captured[0].attributes  # type: ignore[attr-defined]
    assert exported["tubekit.refresh_token"] == "[REDACTED]"
    assert exported["tubekit.tool"] == "upload_video"


def test_error_upsampling_sampler_always_records_error_spans() -> None:
    # ADR D9: spans carrying tubekit.error.code are always RECORD_AND_SAMPLE regardless
    # of ratio; everything else is delegated (dropped at ratio 0.0) (audit finding #9).
    sampler = _ErrorUpsamplingSampler(ratio=0.0)
    error_span = sampler.should_sample(
        None, 0x1234, "tool.upload_video", attributes={"tubekit.error.code": "upstream_error"}
    )
    assert error_span.decision is Decision.RECORD_AND_SAMPLE
    normal_span = sampler.should_sample(None, 0x1234, "tool.upload_video", attributes={})
    assert normal_span.decision is Decision.DROP
