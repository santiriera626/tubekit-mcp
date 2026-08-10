from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Any

from tubekit.models.cfg import ChannelConfig, TokenScope
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.oauth.in_memory import InMemoryTokenStore
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services.errors import ValidationError
from tubekit.services.portfolio_report import (
    _REMEDY_OAUTH,
    _REMEDY_QUOTA,
    _REMEDY_UPSTREAM,
    _REMEDY_VALIDATION,
    _remedy_for,
    run_get_portfolio_report,
)
from tubekit.upstream.errors import NotFound, OAuthExpiredError, UpstreamError

MONETARY = "https://www.googleapis.com/auth/yt-analytics-monetary.readonly"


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
    def get_channel_statistics(self) -> dict[str, Any]:
        return {"title": "T", "subscriber_count": 700, "view_count": 1, "video_count": 1}


def _two_channels() -> dict[str, ChannelConfig]:
    def mk(alias: str) -> ChannelConfig:
        return ChannelConfig(
            alias=alias, channel_id=f"UC{alias:_<10}"[:12].replace("_", "0"),
            gcp_project_id="proj", quota_per_day=10000,
        )

    return {"alpha": mk("alpha"), "lofi": mk("lofi")}


def _store_for(
    channels: dict[str, ChannelConfig],
    scopes_by_alias: dict[str, list[str] | None],
) -> InMemoryTokenStore:
    store = InMemoryTokenStore()
    for alias, cfg in channels.items():
        scopes = scopes_by_alias.get(alias)
        if scopes is not None:
            store.put(
                channel_alias=alias, channel_id=cfg.channel_id,
                gcp_project_id=cfg.gcp_project_id, refresh_token="1//v",
                scopes=scopes,
            )
    return store


def test_portfolio_defaults_to_all_registered_and_isolates_failures(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    channels = _two_channels()
    # "lofi" has NO stored credential -> per-channel oauth failure, isolated.
    store = _store_for(channels, {"alpha": [MONETARY], "lofi": None})
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: "views" in k["metrics"] and not k.get("dimensions"),
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[1000, 900, 600.0, 20, 5]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, actor=("stdio", "local"))
    assert isinstance(result, ToolResultSuccess)
    aliases_in_rows = [r[0] for r in result.data["channels"]["rows"]]
    assert aliases_in_rows == ["alpha"]
    assert result.data["totals"]["channels_ok"] == 1
    assert result.data["totals"]["channels_failed"] == 1
    assert result.data["failures"][0]["alias"] == "lofi"
    assert result.data["failures"][0]["code"] == "oauth_channel_expired"


def test_portfolio_filters_aliases_by_token_scope(make_deps, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    channels = _two_channels()
    store = _store_for(channels, {"alpha": [MONETARY], "lofi": [MONETARY]})
    analytics = _FakeAnalytics()
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    deps.token_scope = TokenScope(allowed_channels=["alpha"], allowed_tools=["*"])
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, actor=("http_token", "tk1"))
    assert isinstance(result, ToolResultSuccess)
    aliases = [r[0] for r in result.data["channels"]["rows"]]
    assert aliases == ["alpha"]  # lofi never enumerated: no cross-channel leak
    # Strongest no-leak form: the excluded channel's channel_id never reaches the
    # analytics client at all — every recorded query targets only "alpha".
    alpha_id = channels["alpha"].channel_id
    lofi_id = channels["lofi"].channel_id
    assert alpha_id != lofi_id  # guard: the ids are actually distinct
    queried_ids = {c["channel_id"] for c in analytics.calls}
    assert queried_ids == {alpha_id}
    assert lofi_id not in queried_ids


def test_portfolio_all_channels_failing_is_failure(make_deps, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    channels = _two_channels()
    store = _store_for(channels, {"alpha": None, "lofi": None})
    deps = make_deps(
        analytics=_FakeAnalytics(), youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, actor=("stdio", "local"))
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.UPSTREAM_ERROR
    assert result.error.details["channels_failed"] == 2


def test_portfolio_rows_carry_period_over_period_deltas(make_deps, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": [MONETARY]})
    analytics = _FakeAnalytics()
    # Current window: 1200 views. Prior window: 1000 views. Delta = +20.0%.
    analytics.on(
        lambda k: k["start_date"] == "2026-06-12" and "views" in k["metrics"]
        and "estimatedRevenue" not in k["metrics"],
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[1200, 1100, 720.0, 30, 6]]},
    )
    analytics.on(
        lambda k: k["start_date"] == "2026-05-15" and "views" in k["metrics"]
        and "estimatedRevenue" not in k["metrics"],
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[1000, 950, 600.0, 20, 5]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, period="28d", actor=("stdio", "local"))
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"]["rows"][0]
    cols = result.data["channels"]["columns"]
    assert row[cols.index("views")] == 1200
    assert row[cols.index("views_delta_pct")] == 20.0


def test_portfolio_rpm_uses_clamped_window_views_as_denominator(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """Owner-approved clamp: portfolio RPM divides clamped-window revenue by
    clamped-window views (matching get_channel_report), NOT full-window views.
    An extra `views` query over [revenue_start, revenue_end] supplies the
    denominator. Full-window views (1000) would give RPM 100.0; the clamped
    denominator (800) gives 125.0 — the discriminating value kills the mutation."""
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": [MONETARY]})
    analytics = _FakeAnalytics()
    # Full-window totals (current 28d window starts 2026-06-12): 1000 views.
    analytics.on(
        lambda k: k.get("dimensions") == [] and "engagedViews" in k["metrics"]
        and k["start_date"] == "2026-06-12",
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[1000, 900, 600.0, 20, 5]]},
    )
    # Prior-window totals (starts 2026-05-15).
    analytics.on(
        lambda k: k.get("dimensions") == [] and "engagedViews" in k["metrics"]
        and k["start_date"] == "2026-05-15",
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[800, 700, 500.0, 15, 4]]},
    )
    # Clamped-window views (revenue_start..revenue_end): 800 -> RPM 125.0.
    analytics.on(lambda k: k["metrics"] == ["views"], {"columns": ["views"], "rows": [[800]]})
    # Revenue over the clamped window (and prior): 100.0.
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        {"columns": ["estimatedRevenue"], "rows": [[100.0]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, period="28d", actor=("stdio", "local"))
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"]["rows"][0]
    cols = result.data["channels"]["columns"]
    assert row[cols.index("monetization_status")] == "ok"
    assert row[cols.index("rpm")] == 125.0  # 100/800*1000, clamped denominator
    # Exactly one clamped-views query, over the revenue window (today-3 clamp):
    clamped = [c for c in analytics.calls if c["metrics"] == ["views"]]
    assert len(clamped) == 1
    assert clamped[0]["start_date"] == "2026-06-12"
    assert clamped[0]["end_date"] == "2026-07-07"


def test_portfolio_empty_revenue_window_skips_query_and_has_no_rpm(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """A custom window entirely inside the ~3-day revenue lag has an empty
    revenue window: the monetary query is skipped, the row degrades to
    ``no_revenue_data`` with no revenue/RPM, and the period reports a null
    ``revenue_complete_until`` (never a date earlier than start)."""
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": [MONETARY]})
    analytics = _FakeAnalytics()
    # Route the window totals so the channel itself succeeds.
    analytics.on(
        lambda k: "views" in k["metrics"] and not k.get("dimensions")
        and "estimatedRevenue" not in k["metrics"],
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[100, 90, 60.0, 2, 1]]},
    )
    # If the monetary query WERE issued it would return rows (proving the bug):
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        {"columns": ["estimatedRevenue"], "rows": [[999.0]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(
        deps=deps, start_date="2026-07-09", end_date="2026-07-09", actor=("stdio", "local")
    )
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"]["rows"][0]
    cols = result.data["channels"]["columns"]
    assert row[cols.index("monetization_status")] == "no_revenue_data"
    assert row[cols.index("estimated_revenue")] is None
    assert row[cols.index("rpm")] is None
    # Neither the revenue query nor the clamped-views query was issued:
    assert not any("estimatedRevenue" in c["metrics"] for c in analytics.calls)
    assert not any(c["metrics"] == ["views"] for c in analytics.calls)
    assert result.data["period"]["revenue_complete_until"] is None


def test_portfolio_lifetime_skips_prior_window_and_deltas(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """period='lifetime' must NOT compute a prior window (it lands in ~1983) nor
    issue its upstream queries: the delta columns are null and no analytics call
    reaches before the lifetime floor (2005-02-14)."""
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": [MONETARY]})
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: not k.get("dimensions") and "engagedViews" in k["metrics"],
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[1000, 900, 600.0, 20, 5]]},
    )
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        {"columns": ["estimatedRevenue"], "rows": [[50.0]]},
    )
    analytics.on(lambda k: k["metrics"] == ["views"], {"columns": ["views"], "rows": [[400]]})
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, period="lifetime", actor=("stdio", "local"))
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"]["rows"][0]
    cols = result.data["channels"]["columns"]
    assert row[cols.index("views_delta_pct")] is None
    assert row[cols.index("revenue_delta_pct")] is None
    # Exactly ONE window-totals query (current only; the ~1983 prior window is skipped):
    totals_calls = [
        c for c in analytics.calls
        if not c.get("dimensions") and "engagedViews" in c["metrics"]
    ]
    assert len(totals_calls) == 1
    # No analytics query reaches before the lifetime floor (the bug queried ~1983):
    assert all(c["start_date"] >= "2005-02-14" for c in analytics.calls)


def test_portfolio_surfaces_quota_warning(make_deps, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The per-channel charge_quota outcome carries an optional quota_warning;
    portfolio must surface it (channel/video already do) rather than discard it."""
    from tubekit.ratelimit.ledger import DecrementOutcome

    warning = {"remaining": 123, "reset_at_unix": 999}
    monkeypatch.setattr("tubekit.services._common.ensure_bucket", lambda *a, **k: None)
    monkeypatch.setattr(
        "tubekit.services._common.check_and_decrement",
        lambda *a, **k: DecrementOutcome(
            allowed=True, units_remaining=123, quota_warning=warning
        ),
    )
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": []})  # credential present, no monetary scope
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: not k.get("dimensions") and "engagedViews" in k["metrics"],
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[100, 90, 60.0, 2, 1]]},
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, actor=("stdio", "local"))
    assert isinstance(result, ToolResultSuccess)
    assert result.data["_quota_warning"] == warning


def test_portfolio_rpm_query_failure_keeps_revenue_and_nulls_rpm(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    """If the clamped-views RPM query fails AFTER revenue already succeeded, the
    monetization block must keep the revenue (status stays 'ok') and null only the
    RPM — NOT degrade the whole block to 'no_revenue_data' and drop the revenue."""
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": [MONETARY]})
    analytics = _FakeAnalytics()
    analytics.on(
        lambda k: not k.get("dimensions") and "engagedViews" in k["metrics"],
        {"columns": ["views", "engagedViews", "estimatedMinutesWatched",
                     "subscribersGained", "subscribersLost"],
         "rows": [[1000, 900, 600.0, 20, 5]]},
    )
    analytics.on(
        lambda k: "estimatedRevenue" in k["metrics"],
        {"columns": ["estimatedRevenue"], "rows": [[100.0]]},
    )
    # The clamped-views (RPM denominator) query fails after revenue succeeded.
    analytics.on(
        lambda k: k["metrics"] == ["views"],
        UpstreamError(
            operation="youtubeAnalytics.reports.query", http_status=500, message="boom"
        ),
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, period="28d", actor=("stdio", "local"))
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"]["rows"][0]
    cols = result.data["channels"]["columns"]
    assert row[cols.index("monetization_status")] == "ok"
    assert row[cols.index("estimated_revenue")] == 100.0
    assert row[cols.index("rpm")] is None


# --- Approved deviation: failures[].remedy derived from the error TYPE ---


def test_remedy_is_derived_per_error_type() -> None:
    """The remedy string is a function of the caught error CLASS, not of a dead
    ``error.details['remedy']`` key the upstream never populates."""
    oauth_channel = ChannelOAuthExpired(
        channel_alias="alpha", token_fp="fp", last_refresh_attempt_at=0,
        upstream_error_message="dead",
    )
    oauth_upstream = OAuthExpiredError(
        operation="youtubeAnalytics.reports.query", http_status=403, message="expired"
    )
    quota = QuotaExceeded(
        bucket_key="proj#analytics", channels_sharing_bucket=["alpha"],
        units_required=3, units_remaining=0, quota_per_day=50000,
        reset_at_unix=0, retry_after_seconds=60, suggestion="wait",
    )
    validation = ValidationError("unknown channel", details={"channel": "ghost"})
    upstream = UpstreamError(
        operation="youtubeAnalytics.reports.query", http_status=500, message="boom"
    )
    not_found = NotFound(operation="videos.list", resource="video")

    # OAuth (both the channel-grant and the HTTP-boundary 401/403 flavours).
    assert _remedy_for(oauth_channel) == _REMEDY_OAUTH
    assert _remedy_for(oauth_upstream) == _REMEDY_OAUTH
    # Quota exhaustion.
    assert _remedy_for(quota) == _REMEDY_QUOTA
    # Bad caller input (e.g. an explicit channels=[...] with an unknown alias).
    assert _remedy_for(validation) == _REMEDY_VALIDATION
    # Any other upstream failure (incl. NotFound) -> generic retry/check remedy.
    assert _remedy_for(upstream) == _REMEDY_UPSTREAM
    assert _remedy_for(not_found) == _REMEDY_UPSTREAM
    # The four buckets are actually distinct strings.
    assert len({_REMEDY_OAUTH, _REMEDY_QUOTA, _REMEDY_VALIDATION, _REMEDY_UPSTREAM}) == 4


def test_portfolio_oauth_failure_carries_oauth_remedy_end_to_end(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": None})  # no credential -> OAuth expiry
    deps = make_deps(
        analytics=_FakeAnalytics(), youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, actor=("stdio", "local"))
    assert isinstance(result, ToolResultFailure)
    failure = result.error.details["failures"][0]
    assert failure["code"] == "oauth_channel_expired"
    assert failure["remedy"] == _REMEDY_OAUTH


def test_portfolio_upstream_failure_carries_generic_remedy_end_to_end(  # type: ignore[no-untyped-def]
    make_deps, monkeypatch
) -> None:
    channels = {"alpha": _two_channels()["alpha"]}
    store = _store_for(channels, {"alpha": [MONETARY]})
    analytics = _FakeAnalytics()
    # The spine totals query (no dimensions) blows up -> per-channel isolation.
    analytics.on(
        lambda k: "views" in k["metrics"] and not k.get("dimensions"),
        UpstreamError(
            operation="youtubeAnalytics.reports.query", http_status=500, message="boom"
        ),
    )
    deps = make_deps(
        analytics=analytics, youtube=_FakeYouTube(),
        registry_channels=channels, store=store,
    )
    monkeypatch.setattr(
        "tubekit.services.portfolio_report._today", lambda: date(2026, 7, 10)
    )
    result = run_get_portfolio_report(deps=deps, actor=("stdio", "local"))
    assert isinstance(result, ToolResultFailure)
    failure = result.error.details["failures"][0]
    assert failure["code"] == "upstream_error"
    assert failure["remedy"] == _REMEDY_UPSTREAM
