from __future__ import annotations

import pytest

from tubekit.config import Settings
from tubekit.telemetry.metrics import Metrics, configure_metrics


def test_configure_metrics_without_endpoint_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    settings = Settings()
    metrics = configure_metrics(settings)
    assert isinstance(metrics, Metrics)
    # Recording against the no-op provider must not raise.
    metrics.tool_calls_total.add(1, {"tool": "upload_video", "channel": "alpha", "outcome": "ok"})
    metrics.quota_units_remaining.set(320, {"bucket_key": "gcp-x#data"})
    metrics.tool_duration_seconds.record(0.42, {"tool": "upload_video"})


def test_metric_instruments_have_expected_names() -> None:
    settings = Settings()
    metrics = configure_metrics(settings)
    assert metrics.tool_calls_total.name == "tubekit.tool_calls_total"  # type: ignore[attr-defined]
    assert (
        metrics.compliance_violations_total.name  # type: ignore[attr-defined]
        == "tubekit.compliance_violations_total"
    )
    assert metrics.oauth_refresh_total.name == "tubekit.oauth_refresh_total"  # type: ignore[attr-defined]
    assert metrics.upstream_errors_total.name == "tubekit.upstream_errors_total"  # type: ignore[attr-defined]
    assert metrics.quota_units_remaining.name == "tubekit.quota.units_remaining"
    assert metrics.tool_duration_seconds.name == "tubekit.tool_duration_seconds"  # type: ignore[attr-defined]
    assert metrics.upload_duration_seconds.name == "tubekit.upload_duration_seconds"  # type: ignore[attr-defined]


def test_gauge_set_tracks_last_value() -> None:
    settings = Settings()
    metrics = configure_metrics(settings)
    metrics.quota_units_remaining.set(5000, {"bucket_key": "gcp-a#data"})
    metrics.quota_units_remaining.set(4900, {"bucket_key": "gcp-a#data"})
    assert metrics.quota_units_remaining.last("gcp-a#data") == 4900
