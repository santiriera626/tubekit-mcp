from __future__ import annotations

from datetime import date

import pytest

from tubekit.services._reporting import (
    bucket_series,
    compute_rpm,
    label_traffic_sources,
    minutes_to_hours,
    resolve_period,
    totals_from,
    try_section,
)
from tubekit.services.errors import ValidationError
from tubekit.upstream.errors import UpstreamError

_TODAY = date(2026, 7, 10)


def test_resolve_period_preset_28d() -> None:
    p = resolve_period(
        preset="28d", start_date=None, end_date=None, granularity="auto", today=_TODAY
    )
    # End = last complete day (today - 1); start = end - 27 days (28-day window).
    assert p.end == date(2026, 7, 9)
    assert p.start == date(2026, 6, 12)
    assert p.granularity == "day"
    assert p.revenue_end == date(2026, 7, 7)  # today - 3
    # Prior window: same length, immediately before.
    assert p.prior_end == date(2026, 6, 11)
    assert p.prior_start == date(2026, 5, 15)


def test_resolve_period_auto_granularity_by_span() -> None:
    p90 = resolve_period(
        preset="90d", start_date=None, end_date=None, granularity="auto", today=_TODAY
    )
    assert p90.granularity == "week"
    p365 = resolve_period(
        preset="365d", start_date=None, end_date=None, granularity="auto", today=_TODAY
    )
    assert p365.granularity == "month"


def test_resolve_period_explicit_dates_override_preset() -> None:
    p = resolve_period(
        preset="28d", start_date="2026-05-01", end_date="2026-05-31",
        granularity="auto", today=_TODAY,
    )
    assert p.preset == "custom"
    assert p.start == date(2026, 5, 1)
    assert p.end == date(2026, 5, 31)


def test_resolve_period_lifetime_uses_lifetime_start() -> None:
    p = resolve_period(
        preset="lifetime", start_date=None, end_date=None, granularity="auto",
        today=_TODAY, lifetime_start=date(2025, 3, 15),
    )
    assert p.start == date(2025, 3, 15)
    assert p.granularity == "month"


def test_resolve_period_rejects_bad_preset_and_inverted_range() -> None:
    with pytest.raises(ValidationError):
        resolve_period(
            preset="13d", start_date=None, end_date=None, granularity="auto", today=_TODAY
        )
    with pytest.raises(ValidationError):
        resolve_period(
            preset="28d", start_date="2026-06-10", end_date="2026-06-01",
            granularity="auto", today=_TODAY,
        )


def test_resolve_period_rejects_unknown_granularity() -> None:
    # The granularity guard lives in resolve_period (bucket_series treats any
    # non-day/week value as month and has no guard of its own).
    with pytest.raises(ValidationError):
        resolve_period(
            preset="28d", start_date=None, end_date=None, granularity="year", today=_TODAY
        )


def test_resolve_period_as_block_is_serializable() -> None:
    p = resolve_period(
        preset="7d", start_date=None, end_date=None, granularity="auto", today=_TODAY
    )
    block = p.as_block()
    assert block["preset"] == "7d"
    assert block["start"] == "2026-07-03"
    assert block["end"] == "2026-07-09"
    assert block["revenue_complete_until"] == "2026-07-07"


def test_bucket_series_week_sums_numeric_columns() -> None:
    columns = ["day", "views", "estimatedMinutesWatched"]
    rows = [
        ["2026-06-01", 10, 60.0],   # Monday
        ["2026-06-02", 20, 120.0],
        ["2026-06-08", 5, 30.0],    # next Monday
    ]
    out = bucket_series(columns=columns, rows=rows, granularity="week")
    assert out["columns"] == ["bucket_start", "views", "estimatedMinutesWatched"]
    assert out["rows"] == [["2026-06-01", 30, 180.0], ["2026-06-08", 5, 30.0]]


def test_bucket_series_month_anchors_first_of_month() -> None:
    columns = ["day", "views"]
    rows = [["2026-05-30", 1], ["2026-05-31", 2], ["2026-06-01", 3]]
    out = bucket_series(columns=columns, rows=rows, granularity="month")
    assert out["rows"] == [["2026-05-01", 3], ["2026-06-01", 3]]


def test_bucket_series_day_passthrough() -> None:
    out = bucket_series(columns=["day", "views"], rows=[["2026-06-01", 1]], granularity="day")
    assert out == {"columns": ["bucket_start", "views"], "rows": [["2026-06-01", 1]]}


def test_compute_rpm_and_hours() -> None:
    assert compute_rpm(412.5, 120000) == 3.44
    assert compute_rpm(10.0, 0) is None
    assert minutes_to_hours(9330.0) == 155.5


def test_label_traffic_sources_inserts_human_label() -> None:
    rows = [["YT_SEARCH", 100, 50.0], ["NO_LINK_OTHER", 10, 5.0], ["UNKNOWN_NEW", 1, 1.0]]
    out = label_traffic_sources(rows)
    assert out[0][:2] == ["YT_SEARCH", "YouTube search"]
    assert out[1][:2] == ["NO_LINK_OTHER", "Direct or unknown"]
    assert out[2][:2] == ["UNKNOWN_NEW", "UNKNOWN_NEW"]  # unknown enums fall back to raw


def test_totals_from_zips_single_row() -> None:
    assert totals_from(["views", "likes"], [[7, 3]]) == {"views": 7, "likes": 3}
    assert totals_from(["views"], []) == {}


def test_quota_costs_registered() -> None:
    from tubekit.ratelimit.costs import cost_for_tool

    assert cost_for_tool("get_channel_report") == 7
    assert cost_for_tool("get_video_report") == 5
    assert cost_for_tool("get_portfolio_report") == 3


def test_service_deps_carries_token_scope_default_none(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps()
    assert deps.token_scope is None


def test_try_section_success_returns_value_and_appends_nothing() -> None:
    warnings: list[dict[str, str]] = []
    result = try_section(warnings, "totals", lambda: {"views": 5})
    assert result == {"views": 5}
    assert warnings == []


def test_try_section_failure_appends_warning_and_returns_none() -> None:
    warnings: list[dict[str, str]] = []

    def boom() -> dict[str, int]:
        raise UpstreamError(operation="op", http_status=500, message="kaboom")

    result = try_section(warnings, "traffic_sources", boom)
    assert result is None
    assert warnings == [
        {"section": "traffic_sources", "code": "upstream_error", "message": "kaboom"}
    ]
