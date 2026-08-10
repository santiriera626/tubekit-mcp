from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from tubekit.models.cfg import ChannelConfig
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.services.video_report import run_get_video_report
from tubekit.upstream.errors import NotFound, OAuthExpiredError

MONETARY = "https://www.googleapis.com/auth/yt-analytics-monetary.readonly"


def _monetary_store(channel: ChannelConfig) -> InMemoryTokenStore:
    store = InMemoryTokenStore()
    store.put(
        channel_alias=channel.alias, channel_id=channel.channel_id,
        gcp_project_id=channel.gcp_project_id, refresh_token="1//valid",
        scopes=[MONETARY],
    )
    return store


class _FakeAnalytics:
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
    def __init__(self, details: dict[str, Any] | None = None) -> None:
        self._details = details or {
            "snippet": {"title": "Video 60min", "publishedAt": "2026-05-15T08:00:00Z"},
            "statistics": {"viewCount": "5000", "likeCount": "150", "commentCount": "12"},
            "contentDetails": {"duration": "PT1H0M3S"},
            "status": {"privacyStatus": "public", "madeForKids": False},
        }

    def get_video_details(self, *, video_id: str) -> dict[str, Any]:
        if isinstance(self._details, Exception):
            raise self._details
        return self._details


def test_video_report_lifetime_window_starts_at_published_at(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    analytics = _FakeAnalytics()
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["period"]["start"] == "2026-05-15"
    assert result.data["video"]["title"] == "Video 60min"
    assert result.data["video"]["duration_seconds"] == 3603
    # Every analytics call is video-filtered:
    assert all(c.get("filters") == "video==vid1" for c in analytics.calls)


def test_video_report_missing_video_is_not_found(make_deps, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    yt = _FakeYouTube()
    yt._details = NotFound(operation="youtube.videos.list", resource="video ghost")  # type: ignore[assignment]
    deps = make_deps(analytics=_FakeAnalytics(), youtube=yt)
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="ghost", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.NOT_FOUND


def test_video_report_monetization_block_same_enum_as_channel_report(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    deps = make_deps(analytics=_FakeAnalytics(), youtube=_FakeYouTube())
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["monetization"]["status"] == "no_monetary_scope"
    assert "ypp_progress" not in result.data["monetization"]  # channel-level concept


def test_video_report_monetized_ok_computes_rpm_and_echoes_complete_until(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """Monetary scope granted + revenue rows -> status 'ok': RPM is computed from
    the clamped-window views returned by the monetary query, and
    ``revenue_complete_until`` echoes the clamped ``revenue_end`` (today-3)."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        {"columns": ["estimatedRevenue", "cpm", "monetizedPlaybacks", "views"],
         "rows": [[100.0, 4.0, 5000, 40000]]},
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel))
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    mon = result.data["monetization"]
    assert mon["status"] == "ok"
    assert mon["revenue"]["estimated_revenue"] == 100.0
    assert mon["revenue"]["rpm"] == 2.5  # 100 / 40000 * 1000, clamped-window views
    assert mon["revenue"]["revenue_complete_until"] == "2026-07-07"
    # The monetary sub-query was clamped to today-3:
    monetary = [c for c in analytics.calls if "estimatedRevenue" in c["metrics"]]
    assert monetary and all(c["end_date"] == "2026-07-07" for c in monetary)


def test_video_report_monetary_403_degrades_never_oauth(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """Global Constraint pin: OAuthExpiredError subclasses UpstreamError, so a 403
    on the monetary sub-query must degrade to 'no_revenue_data', NEVER surface as
    an OAUTH_CHANNEL_EXPIRED failure (a healthy non-YPP video is not a dead grant)."""
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        OAuthExpiredError(
            operation="youtubeAnalytics.reports.query", http_status=403, message="no ypp"
        ),
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel))
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)  # NOT a failure
    assert result.data["monetization"]["status"] == "no_revenue_data"


def test_video_report_invalid_period_does_not_charge_quota(  # type: ignore[no-untyped-def]
    make_deps, engine, monkeypatch
) -> None:
    """Period validation must run BEFORE charge_quota: an invalid period returns
    validation_error and leaves the analytics quota untouched; a valid (default
    lifetime) period, as a control, DOES charge."""
    from sqlalchemy import text

    deps = make_deps(analytics=_FakeAnalytics(), youtube=_FakeYouTube())
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))

    def _charges() -> int:
        with engine.connect() as conn:
            return int(
                conn.execute(
                    text("SELECT COUNT(*) FROM quota_ledger WHERE tool = 'get_video_report'")
                ).scalar_one()
            )

    bad = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", period="13d", actor=("stdio", "local")
    )
    assert isinstance(bad, ToolResultFailure)
    assert bad.error.code is ErrorCode.VALIDATION_ERROR
    assert _charges() == 0  # invalid period must not burn the analytics quota

    ok = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )
    assert isinstance(ok, ToolResultSuccess)
    assert _charges() == 1


def test_video_report_malformed_published_at_maps_to_upstream_error(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """A malformed publishedAt from upstream must be classified as upstream_error,
    not escape as an internal -32603 from an unguarded datetime.fromisoformat."""
    yt = _FakeYouTube(
        details={
            "snippet": {"title": "X", "publishedAt": "not-a-date"},
            "statistics": {"viewCount": "1", "likeCount": "0", "commentCount": "0"},
            "contentDetails": {"duration": "PT1M0S"},
            "status": {"privacyStatus": "public", "madeForKids": False},
        }
    )
    deps = make_deps(analytics=_FakeAnalytics(), youtube=yt)
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR


def test_video_report_empty_revenue_window_skips_query_and_reports_lag(  # type: ignore[no-untyped-def]
    make_deps, channel, monkeypatch
) -> None:
    """A custom window entirely inside the ~3-day revenue lag has an empty revenue
    window: the monetary query is skipped and the block degrades to a lag-specific
    'no_revenue_data', with a null period ``revenue_complete_until``."""
    analytics = _FakeAnalytics()
    # If the monetary query WERE issued it would return rows (proving the bug):
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        {"columns": ["estimatedRevenue", "cpm", "monetizedPlaybacks", "views"],
         "rows": [[999.0, 4.0, 5000, 40000]]},
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube(), store=_monetary_store(channel))
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))
    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1",
        start_date="2026-07-09", end_date="2026-07-09", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    mon = result.data["monetization"]
    assert mon["status"] == "no_revenue_data"
    assert "revenue" not in mon
    assert "reporting lag" in mon["remedy"]  # lag-specific, distinct from not-in-YPP
    assert not any("estimatedRevenue" in c["metrics"] for c in analytics.calls)
    assert result.data["period"]["revenue_complete_until"] is None


def test_video_report_malformed_day_cell_maps_to_upstream_error(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """A malformed `day` cell must not escape as an internal -32603.

    `bucket_series` only parses dates when the granularity is week/month — a
    lifetime report on a video older than 31 days takes exactly that path, and
    it parsed the cell with no guard while `channel_report` had already decided
    the same bad cell is a 502 from upstream. Same data, two verdicts; the one
    without an envelope also metered the call as a success.
    """
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: k.get("dimensions") == ["day"],
        {"columns": ["day", "views"], "rows": [["not-a-date", 10]]},
    )
    deps = make_deps(analytics=analytics, youtube=_FakeYouTube())
    monkeypatch.setattr("tubekit.services.video_report._today", lambda: date(2026, 7, 10))

    result = run_get_video_report(
        deps=deps, channel="alpha", video_id="vid1", actor=("stdio", "local")
    )

    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR
