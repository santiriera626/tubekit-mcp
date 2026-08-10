"""OpenTelemetry metric catalog (ADR D9).

A single `Metrics` object owns every instrument named in the ADR. The gauge is
implemented as an asynchronous observable callback fed by an internal
last-value map, which is the OTel-idiomatic way to model a settable gauge while
keeping synchronous `set(...)` ergonomics for the call sites.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable
from dataclasses import dataclass

from opentelemetry import metrics
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.metrics import CallbackOptions, Counter, Histogram, Meter, Observation
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource

from tubekit import __version__
from tubekit.config import Settings


class _LastValueGauge:
    """A thread-safe settable gauge backed by an observable callback."""

    name = "tubekit.quota.units_remaining"

    def __init__(self, meter: Meter) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, tuple[float, dict[str, str]]] = {}
        meter.create_observable_gauge(
            name=self.name,
            callbacks=[self._observe],
            description="Remaining quota units per physical bucket.",
        )

    def set(self, value: float, attributes: dict[str, str]) -> None:
        key = attributes.get("bucket_key", "")
        with self._lock:
            self._values[key] = (value, dict(attributes))

    def last(self, bucket_key: str) -> float | None:
        with self._lock:
            entry = self._values.get(bucket_key)
        return None if entry is None else entry[0]

    def _observe(self, _options: CallbackOptions) -> Iterable[Observation]:
        with self._lock:
            snapshot = list(self._values.values())
        return [Observation(value, attrs) for value, attrs in snapshot]


@dataclass
class Metrics:
    tool_calls_total: Counter
    compliance_violations_total: Counter
    oauth_refresh_total: Counter
    upstream_errors_total: Counter
    quota_units_remaining: _LastValueGauge
    tool_duration_seconds: Histogram
    upload_duration_seconds: Histogram


def configure_metrics(settings: Settings) -> Metrics:
    """Build the meter provider and instantiate every instrument.

    With no `otlp_endpoint`, a MeterProvider with no reader is registered:
    recording is a no-op and never crashes (zero-crash local dev, ADR D9).
    """
    resource = Resource.create(
        {
            "service.name": settings.otel_service_name,
            "service.version": __version__,
            "deployment.environment": settings.env,
        }
    )
    readers: list[PeriodicExportingMetricReader] = []
    if settings.otlp_endpoint:
        exporter = OTLPMetricExporter(endpoint=settings.otlp_endpoint, insecure=True)
        readers.append(PeriodicExportingMetricReader(exporter))

    provider = MeterProvider(resource=resource, metric_readers=readers)
    metrics.set_meter_provider(provider)
    meter = provider.get_meter("tubekit")

    return Metrics(
        tool_calls_total=meter.create_counter(
            "tubekit.tool_calls_total", description="Tool calls by tool, channel, outcome."
        ),
        compliance_violations_total=meter.create_counter(
            "tubekit.compliance_violations_total",
            description="Compliance violations by rule_id and severity.",
        ),
        oauth_refresh_total=meter.create_counter(
            "tubekit.oauth_refresh_total", description="OAuth refreshes by channel and outcome."
        ),
        upstream_errors_total=meter.create_counter(
            "tubekit.upstream_errors_total",
            description="Upstream YouTube errors by tool and http_status.",
        ),
        quota_units_remaining=_LastValueGauge(meter),
        tool_duration_seconds=meter.create_histogram(
            "tubekit.tool_duration_seconds", unit="s", description="Tool wall-clock duration."
        ),
        upload_duration_seconds=meter.create_histogram(
            "tubekit.upload_duration_seconds", unit="s", description="Upload duration by channel."
        ),
    )
