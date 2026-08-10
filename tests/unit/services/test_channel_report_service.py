from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from tubekit.models.cfg import ChannelConfig
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.services.channel_report import run_get_channel_report
from tubekit.upstream.errors import OAuthExpiredError, UpstreamError

MONETARY = "https://www.googleapis.com/auth/yt-analytics-monetary.readonly"


class _FakeAnalytics:
    """Routes query() calls by predicate; records every call's kwargs."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._routes: list[tuple[Callable[[dict[str, Any]], bool], Any]] = []

    def on(self, pred: Callable[[dict[str, Any]], bool], resp: Any) -> None:
        self._routes.append((pred, resp))

    def query(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        for pred, resp in self._routes:
            if pred(kwargs):
                if isinstance(resp, Exception):
                    raise resp
                return resp  # type: ignore[no-any-return]
        return {"columns": [], "rows": []}


class _FakeYouTube:
    def __init__(self) -> None:
        self.stats = {
            "title": "Alpha Channel", "subscriber_count": 1520,
            "view_count": 204000, "video_count": 48,
        }
        self.video_titles: dict[str, str] = {}
        self.title_calls: list[list[str]] = []

    def get_channel_statistics(self) -> dict[str, Any]:
        return dict(self.stats)

    def get_video_titles(self, *, video_ids: list[str]) -> dict[str, str]:
        self.title_calls.append(list(video_ids))
        return {v: self.video_titles[v] for v in video_ids if v in self.video_titles}


def _monetary_store(channel: ChannelConfig) -> InMemoryTokenStore:
    store = InMemoryTokenStore()
    store.put(
        channel_alias=channel.alias, channel_id=channel.channel_id,
        gcp_project_id=channel.gcp_project_id, refresh_token="1//valid",
        scopes=[MONETARY],
    )
    return store


def test_channel_report_without_monetary_scope_reports_status_and_ypp(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-07-01", 100, 90, 600.0, 5, 1, 10, 2, 3]]},
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    mon = result.data["monetization"]
    assert mon["status"] == "no_monetary_scope"
    assert "remedy" in mon
    assert mon["ypp_progress"]["subscribers"]["current"] == 1520
    # No monetary metrics were ever requested upstream:
    for call in analytics.calls:
        assert "estimatedRevenue" not in call["metrics"]


def test_channel_report_monetary_403_degrades_to_no_revenue_data(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """H-risk pin: a 403 on the monetary sub-query must NOT surface as
    OAUTH_CHANNEL_EXPIRED (upstream maps 403->OAuthExpiredError)."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        OAuthExpiredError(
            operation="youtubeAnalytics.reports.query", http_status=403, message="no ypp"
        ),
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel)
    )
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="28d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)  # NOT a failure
    assert result.data["monetization"]["status"] == "no_revenue_data"


def test_channel_report_monetized_includes_revenue_and_computed_rpm(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-06-15", 120000, 110000, 9330.0, 850, 10, 900, 40, 60]]},
    )
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"] and not k.get("dimensions"),
        {"columns": ["estimatedRevenue", "estimatedAdRevenue", "estimatedRedPartnerRevenue",
                     "cpm", "playbackBasedCpm", "monetizedPlaybacks", "adImpressions"],
         "rows": [[412.5, 400.0, 12.5, 4.1, 5.2, 80000, 100000]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel)
    )
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="28d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    mon = result.data["monetization"]
    assert mon["status"] == "ok"
    assert mon["currency"] == "USD"
    assert mon["revenue"]["estimated_revenue"] == 412.5
    assert mon["revenue"]["rpm"] == 3.44  # 412.5 / 120000 * 1000, computed NOT from API
    # Monetary sub-query was clamped to today-3:
    monetary_calls = [c for c in analytics.calls if "estimatedRevenue" in c["metrics"]]
    assert all(c["end_date"] == "2026-07-07" for c in monetary_calls)


def test_channel_report_empty_revenue_window_skips_query_and_reports_lag(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """A custom window lying entirely inside the ~3-day revenue lag has an empty
    revenue window (revenue_start > revenue_end). The monetary sub-query must be
    SKIPPED (issuing it guarantees a 400) and the block must degrade to a
    lag-specific ``no_revenue_data`` — NOT ``ok`` with a nonsense
    ``revenue_complete_until`` earlier than the window start."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-07-09", 100, 90, 600.0, 5, 1, 10, 2, 3]]},
    )
    # If the monetary query WERE issued it would return rows (proving the bug):
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"] and not k.get("dimensions"),
        {"columns": ["estimatedRevenue", "estimatedAdRevenue", "estimatedRedPartnerRevenue",
                     "cpm", "playbackBasedCpm", "monetizedPlaybacks", "adImpressions"],
         "rows": [[999.0, 900.0, 99.0, 4.1, 5.2, 80000, 100000]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel)
    )
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha",
        start_date="2026-07-09", end_date="2026-07-09", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    mon = result.data["monetization"]
    assert mon["status"] == "no_revenue_data"
    assert "revenue" not in mon  # no revenue block computed
    assert "reporting lag" in mon["remedy"]  # lag-specific, distinct from not-in-YPP
    # The guaranteed-failing monetary sub-query was never issued:
    assert not any("estimatedRevenue" in c["metrics"] for c in analytics.calls)
    # The period must not claim completion earlier than the window start:
    assert result.data["period"]["revenue_complete_until"] is None


def test_channel_report_section_failure_lands_in_warnings(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["insightTrafficSourceType"],
        UpstreamError(
            operation="youtubeAnalytics.reports.query", http_status=500, message="boom"
        ),
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    assert any(w["section"] == "traffic_sources" for w in result.data["warnings"])


def test_channel_report_unknown_channel_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(analytics=_FakeAnalytics(), youtube=_FakeYouTube())
    result = run_get_channel_report(
        deps=deps, channel="ghost", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_channel_report_invalid_period_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps(analytics=_FakeAnalytics(), youtube=_FakeYouTube())
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="13d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_channel_report_top_videos_titles_resolved_via_batched_lookup(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """Titles must come from a batched id lookup of the ACTUAL top-video ids —
    not from paging recent uploads, which misses older top performers."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-07-01", 100, 90, 600.0, 5, 1, 10, 2, 3]]},
    )
    analytics.on(
        lambda k: k.get("dimensions") == ["video"],
        {"columns": ["video", "views", "estimatedMinutesWatched",
                     "averageViewPercentage"],
         "rows": [["vidOld", 5000, 300.0, 45.2], ["vidNew", 3000, 120.0, 61.0]]},
    )
    youtube = _FakeYouTube()
    youtube.video_titles = {"vidOld": "Old Video (2024)", "vidNew": "Ocean Waves"}
    deps = make_deps(analytics=analytics, youtube=youtube)
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    top = result.data["top_videos"]
    assert top["columns"] == [
        "video_id", "title", "views", "watch_hours", "average_view_percentage"
    ]
    assert top["rows"][0] == ["vidOld", "Old Video (2024)", 5000, 5.0, 45.2]
    assert top["rows"][1] == ["vidNew", "Ocean Waves", 3000, 2.0, 61.0]
    # The lookup was batched over exactly the analytics top-video ids:
    assert youtube.title_calls == [["vidOld", "vidNew"]]


def _monetized_day_route(analytics: _FakeAnalytics) -> None:
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-06-15", 120000, 110000, 9330.0, 850, 10, 900, 40, 60]]},
    )


def _monetized_totals_route(analytics: _FakeAnalytics) -> None:
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"] and not k.get("dimensions"),
        {"columns": ["estimatedRevenue", "estimatedAdRevenue", "estimatedRedPartnerRevenue",
                     "cpm", "playbackBasedCpm", "monetizedPlaybacks", "adImpressions"],
         "rows": [[412.5, 400.0, 12.5, 4.1, 5.2, 80000, 100000]]},
    )


def test_channel_report_monetized_adds_per_video_and_content_type_revenue(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """When monetization.status == "ok": top_videos gains an estimated_revenue
    column (per data source c, sort=-estimatedRevenue) plus a nested revenue-
    sorted list; content_type gains an estimated_revenue column. Per-video
    revenue for a top-by-views video absent from the top-by-revenue list is null
    (not-applicable), matching the payload's null-cell convention."""
    analytics = _FakeAnalytics()
    _monetized_day_route(analytics)
    _monetized_totals_route(analytics)
    # (b) top by views — no revenue metric.
    analytics.on(
        lambda k: k.get("dimensions") == ["video"] and "estimatedRevenue" not in k["metrics"],
        {"columns": ["video", "views", "estimatedMinutesWatched", "averageViewPercentage"],
         "rows": [["vidA", 5000, 300.0, 45.0], ["vidB", 3000, 200.0, 50.0]]},
    )
    # (c) top by revenue — scope-gated, sort=-estimatedRevenue, clamped window.
    analytics.on(
        lambda k: k.get("dimensions") == ["video"] and "estimatedRevenue" in k["metrics"],
        {"columns": ["video", "views", "estimatedMinutesWatched", "averageViewPercentage",
                     "estimatedRevenue"],
         "rows": [["vidB", 3000, 200.0, 50.0, 80.0], ["vidC", 1000, 90.0, 40.0, 30.0]]},
    )
    # (e) content type — no revenue metric.
    analytics.on(
        lambda k: k.get("dimensions") == ["creatorContentType"]
        and "estimatedRevenue" not in k["metrics"],
        {"columns": ["creatorContentType", "views", "estimatedMinutesWatched"],
         "rows": [["videoOnDemand", 8000, 500.0], ["shorts", 2000, 60.0]]},
    )
    # content-type revenue — scope-gated, clamped window.
    analytics.on(
        lambda k: k.get("dimensions") == ["creatorContentType"]
        and "estimatedRevenue" in k["metrics"],
        {"columns": ["creatorContentType", "estimatedRevenue"],
         "rows": [["videoOnDemand", 300.0], ["shorts", 12.5]]},
    )
    youtube = _FakeYouTube()
    youtube.video_titles = {"vidA": "A", "vidB": "B", "vidC": "C"}
    deps = make_deps(analytics=analytics, youtube=youtube, store=_monetary_store(channel))
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="28d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["monetization"]["status"] == "ok"

    top = result.data["top_videos"]
    assert top["columns"] == [
        "video_id", "title", "views", "watch_hours",
        "average_view_percentage", "estimated_revenue",
    ]
    # by-views list keeps view order; revenue joined from the by-revenue query.
    assert top["rows"][0] == ["vidA", "A", 5000, 5.0, 45.0, None]  # not in revenue top-N
    assert top["rows"][1] == ["vidB", "B", 3000, 3.3, 50.0, 80.0]
    # nested revenue-sorted list.
    assert top["by_revenue"]["columns"] == top["columns"]
    assert top["by_revenue"]["rows"][0] == ["vidB", "B", 3000, 3.3, 50.0, 80.0]
    assert top["by_revenue"]["rows"][1] == ["vidC", "C", 1000, 1.5, 40.0, 30.0]
    # ONE batched title lookup over the union of by-views + by-revenue ids.
    assert youtube.title_calls == [["vidA", "vidB", "vidC"]]

    content = result.data["content_type"]
    assert content["columns"] == ["type", "views", "watch_hours", "estimated_revenue"]
    assert content["rows"][0] == ["videoOnDemand", 8000, 8.3, 300.0]
    assert content["rows"][1] == ["shorts", 2000, 1.0, 12.5]

    # Every monetary sub-query used the clamped window end (today-3 == 2026-07-07).
    monetary_calls = [c for c in analytics.calls if "estimatedRevenue" in c["metrics"]]
    assert monetary_calls  # sanity: the per-video + content revenue queries ran
    assert all(c["end_date"] == "2026-07-07" for c in monetary_calls)
    assert all(c["currency"] == "USD" for c in monetary_calls)


def test_channel_report_per_video_revenue_403_degrades_without_breaking_sections(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """A 403 on the per-video/content revenue sub-query must NOT break the base
    top_videos or content_type sections nor surface OAUTH_CHANNEL_EXPIRED: the
    optional estimated_revenue enrichment is simply omitted."""
    analytics = _FakeAnalytics()
    _monetized_day_route(analytics)
    _monetized_totals_route(analytics)  # monetization.status stays "ok"
    analytics.on(
        lambda k: k.get("dimensions") == ["video"] and "estimatedRevenue" not in k["metrics"],
        {"columns": ["video", "views", "estimatedMinutesWatched", "averageViewPercentage"],
         "rows": [["vidA", 5000, 300.0, 45.0]]},
    )
    analytics.on(
        lambda k: k.get("dimensions") == ["creatorContentType"]
        and "estimatedRevenue" not in k["metrics"],
        {"columns": ["creatorContentType", "views", "estimatedMinutesWatched"],
         "rows": [["videoOnDemand", 8000, 500.0]]},
    )
    # Both per-item revenue sub-queries 403 (maps to OAuthExpiredError upstream).
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"] and bool(k.get("dimensions")),
        OAuthExpiredError(
            operation="youtubeAnalytics.reports.query", http_status=403, message="no ypp"
        ),
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel))
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="28d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)  # NOT a failure
    assert result.data["monetization"]["status"] == "ok"
    top = result.data["top_videos"]
    # Base by-views list intact; no revenue column, no by_revenue list.
    assert top["columns"] == [
        "video_id", "title", "views", "watch_hours", "average_view_percentage",
    ]
    assert top["rows"][0][0] == "vidA"
    assert "by_revenue" not in top
    content = result.data["content_type"]
    assert content["columns"] == ["type", "views", "watch_hours"]
    assert content["rows"][0][0] == "videoOnDemand"


def test_channel_report_without_monetary_scope_omits_per_video_revenue(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """No monetary scope: no estimated_revenue column, no by_revenue list, no
    estimated_revenue in content_type, and zero per-video revenue queries."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-07-01", 100, 90, 600.0, 5, 1, 10, 2, 3]]},
    )
    analytics.on(
        lambda k: k.get("dimensions") == ["video"],
        {"columns": ["video", "views", "estimatedMinutesWatched", "averageViewPercentage"],
         "rows": [["vidA", 5000, 300.0, 45.0]]},
    )
    analytics.on(
        lambda k: k.get("dimensions") == ["creatorContentType"],
        {"columns": ["creatorContentType", "views", "estimatedMinutesWatched"],
         "rows": [["videoOnDemand", 8000, 500.0]]},
    )
    youtube = _FakeYouTube()
    youtube.video_titles = {"vidA": "A"}
    deps = make_deps(analytics=analytics, youtube=youtube)  # default store: no monetary scope
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    top = result.data["top_videos"]
    assert top["columns"] == [
        "video_id", "title", "views", "watch_hours", "average_view_percentage",
    ]
    assert "by_revenue" not in top
    assert result.data["content_type"]["columns"] == ["type", "views", "watch_hours"]
    for call in analytics.calls:
        assert "estimatedRevenue" not in call["metrics"]


def test_channel_report_invalid_period_does_not_charge_quota(  # type: ignore[no-untyped-def]
    make_deps, engine, monkeypatch
) -> None:
    """Period validation must run BEFORE charge_quota: an invalid period returns
    validation_error and leaves the analytics quota untouched. A valid period, as
    a control, DOES charge — proving the charge still happens after validation."""
    from sqlalchemy import text

    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["2026-07-01", 100, 90, 600.0, 5, 1, 10, 2, 3]]},
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )

    def _charges() -> int:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT COUNT(*) FROM quota_ledger WHERE tool = 'get_channel_report'")
                ).scalar_one()
            )

    bad = run_get_channel_report(
        deps=deps, channel="alpha", period="13d", actor=("stdio", "local")
    )
    assert isinstance(bad, ToolResultFailure)
    assert bad.error.code is ErrorCode.VALIDATION_ERROR
    assert _charges() == 0  # invalid period must not burn the analytics quota

    ok = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(ok, ToolResultSuccess)
    assert _charges() == 1


def test_channel_report_top_by_revenue_zero_rows_omits_revenue_column(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """The top-by-revenue sub-query can succeed with ZERO rows. That must not
    leave an all-null estimated_revenue column with no by_revenue list: the
    per-item revenue enrichment is dropped cleanly, exactly as when it is absent."""
    analytics = _FakeAnalytics()
    _monetized_day_route(analytics)
    _monetized_totals_route(analytics)  # monetization.status == "ok"
    analytics.on(
        lambda k: k.get("dimensions") == ["video"] and "estimatedRevenue" not in k["metrics"],
        {"columns": ["video", "views", "estimatedMinutesWatched", "averageViewPercentage"],
         "rows": [["vidA", 5000, 300.0, 45.0]]},
    )
    # top-by-revenue succeeds but returns NO rows.
    analytics.on(
        lambda k: k.get("dimensions") == ["video"] and "estimatedRevenue" in k["metrics"],
        {"columns": ["video", "views", "estimatedMinutesWatched", "averageViewPercentage",
                     "estimatedRevenue"],
         "rows": []},
    )
    # content_type kept clean (rows present) so only top_videos is under test.
    analytics.on(
        lambda k: k.get("dimensions") == ["creatorContentType"]
        and "estimatedRevenue" not in k["metrics"],
        {"columns": ["creatorContentType", "views", "estimatedMinutesWatched"],
         "rows": [["videoOnDemand", 8000, 500.0]]},
    )
    analytics.on(
        lambda k: k.get("dimensions") == ["creatorContentType"]
        and "estimatedRevenue" in k["metrics"],
        {"columns": ["creatorContentType", "estimatedRevenue"],
         "rows": [["videoOnDemand", 300.0]]},
    )
    youtube = _FakeYouTube()
    youtube.video_titles = {"vidA": "A"}
    deps = make_deps(analytics=analytics, youtube=youtube, store=_monetary_store(channel))
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="28d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["monetization"]["status"] == "ok"
    top = result.data["top_videos"]
    assert top["columns"] == [
        "video_id", "title", "views", "watch_hours", "average_view_percentage",
    ]
    assert "by_revenue" not in top
    assert all(len(r) == 5 for r in top["rows"])  # no trailing all-null revenue cell


def test_channel_report_malformed_day_value_maps_to_upstream_error(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """A malformed day cell from upstream must be classified as upstream_error,
    not escape as an internal -32603 from an unguarded date.fromisoformat."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [["not-a-date", 100, 90, 600.0, 5, 1, 10, 2, 3]]},
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR


def test_channel_report_day_series_failure_is_fatal(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """The day series is the report's spine: an UpstreamError on it fails the
    WHOLE report (unlike optional sections, which degrade to warnings)."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        UpstreamError(
            operation="youtubeAnalytics.reports.query", http_status=500, message="boom"
        ),
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR


def test_channel_report_rpm_denominator_excludes_days_after_revenue_window(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """Day rows AFTER revenue_complete_until (today-3) must not inflate the RPM
    denominator: revenue is clamped to 2026-07-07, so 07-08/07-09 views are
    excluded from the computed RPM."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost", "likes", "comments", "shares"],
         "rows": [
             ["2026-07-05", 100000, 90000, 6000.0, 10, 1, 50, 5, 5],
             ["2026-07-08", 50000, 45000, 3000.0, 5, 0, 20, 2, 2],
             ["2026-07-09", 30000, 27000, 1800.0, 3, 0, 10, 1, 1],
         ]},
    )
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"] and not k.get("dimensions"),
        {"columns": ["estimatedRevenue", "estimatedAdRevenue", "estimatedRedPartnerRevenue",
                     "cpm", "playbackBasedCpm", "monetizedPlaybacks", "adImpressions"],
         "rows": [[420.0, 400.0, 20.0, 4.1, 5.2, 80000, 100000]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel)
    )
    monkeypatch.setattr(
        "tubekit.services.channel_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_channel_report(
        deps=deps, channel="alpha", period="7d", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    # 420.0 / 100000 * 1000 (07-05 only). A broken clamp summing all rows
    # (180000 views) would yield 2.33 instead.
    assert result.data["monetization"]["revenue"]["rpm"] == 4.2
