"""run_get_channel_report — single-channel health report (spec 2026-07-10).

Read-only; charges a fixed 7 units against the #analytics bucket. Non-fatal
section failures degrade into ``warnings`` instead of failing the report. The
monetization block is ALWAYS present with an explicit status; a 403 on the
monetary sub-query degrades to ``no_revenue_data`` (403 maps to
OAuthExpiredError upstream — propagating it would misdiagnose a healthy
non-YPP channel as needing re-bootstrap).
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from tubekit.models.envelope import ToolResult
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    resolve_channel,
    success_with_quota,
)
from tubekit.services._reporting import (
    CURRENCY,
    ResolvedPeriod,
    bucket_series,
    compute_rpm,
    has_monetary_scope,
    label_traffic_sources,
    minutes_to_hours,
    resolve_period,
    totals_from,
    try_section,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

if TYPE_CHECKING:  # types only; no runtime import (D10-safe, mirrors deps.py)
    from tubekit.upstream.analytics_client import AnalyticsClient
    from tubekit.upstream.youtube_client import YouTubeClient


_TOOL = "get_channel_report"

_SERIES_METRICS = [
    "views", "engagedViews", "estimatedMinutesWatched",
    "subscribersGained", "subscribersLost", "likes", "comments", "shares",
]
_REVENUE_TOTALS_METRICS = [
    "estimatedRevenue", "estimatedAdRevenue", "estimatedRedPartnerRevenue",
    "cpm", "playbackBasedCpm", "monetizedPlaybacks", "adImpressions",
]
# Base per-video metrics for the top-videos lists; the revenue-sorted list
# (spec data source c) appends "estimatedRevenue" and is scope-gated.
_TOP_VIDEO_METRICS = ["views", "estimatedMinutesWatched", "averageViewPercentage"]


def _today() -> date:
    """Seam for tests; the service is otherwise wall-clock dependent."""
    return date.today()


def _totals_block(raw: dict[str, Any]) -> dict[str, Any]:
    gained = int(raw.get("subscribersGained", 0))
    lost = int(raw.get("subscribersLost", 0))
    return {
        "views": int(raw.get("views", 0)),
        "engaged_views": int(raw.get("engagedViews", 0)),
        "watch_hours": minutes_to_hours(float(raw.get("estimatedMinutesWatched", 0.0))),
        "subscribers_gained": gained,
        "subscribers_lost": lost,
        "subscribers_net": gained - lost,
        "likes": int(raw.get("likes", 0)),
        "comments": int(raw.get("comments", 0)),
        "shares": int(raw.get("shares", 0)),
        "average_view_duration_seconds": float(raw.get("averageViewDuration", 0.0)),
    }


def _monetization_block(
    *,
    deps: ServiceDeps,
    alias: str,
    channel_id: str,
    period: ResolvedPeriod,
    subscriber_count: int,
    revenue_window_views: int,
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    analytics = deps.analytics_for(alias)
    if not has_monetary_scope(deps, alias):
        return {
            "status": "no_monetary_scope",
            "currency": CURRENCY,
            "remedy": (
                "re-run `tubekit setup-channel` for this alias adding the "
                "yt-analytics-monetary.readonly scope"
            ),
            "ypp_progress": _ypp_progress(
                analytics=analytics, channel_id=channel_id,
                subscriber_count=subscriber_count, today=_today(), warnings=warnings,
            ),
        }
    if period.revenue_window_empty:
        # The whole window is inside the ~3-day revenue lag: the monetary query
        # would be a guaranteed 400 (revenue_start > revenue_end). Skip it and
        # report a lag-specific status, distinct from the not-in-YPP message.
        return {
            "status": "no_revenue_data",
            "currency": CURRENCY,
            "remedy": (
                "the requested window lies entirely within the ~3-day revenue "
                "reporting lag; widen the window to include older days"
            ),
            "ypp_progress": _ypp_progress(
                analytics=analytics, channel_id=channel_id,
                subscriber_count=subscriber_count, today=_today(), warnings=warnings,
            ),
        }
    try:
        raw = analytics.query(
            channel_id=channel_id,
            metrics=list(_REVENUE_TOTALS_METRICS),
            dimensions=[],
            start_date=period.revenue_start.isoformat(),
            end_date=period.revenue_end.isoformat(),
            currency=CURRENCY,
        )
    except UpstreamError:
        # Includes OAuthExpiredError (403): scope stored but revenue not
        # exposed — channel not in YPP, or grant lacks the monetary scope.
        return {
            "status": "no_revenue_data",
            "currency": CURRENCY,
            "remedy": (
                "channel is not in the YouTube Partner Program, or the granted "
                "consent lacks monetary scope; revenue appears once YPP is active"
            ),
            "ypp_progress": _ypp_progress(
                analytics=analytics, channel_id=channel_id,
                subscriber_count=subscriber_count, today=_today(), warnings=warnings,
            ),
        }
    totals = totals_from(raw["columns"], raw["rows"])
    if not totals:
        return {
            "status": "no_revenue_data",
            "currency": CURRENCY,
            "remedy": "no revenue rows for this window; channel may not be monetized yet",
            "ypp_progress": _ypp_progress(
                analytics=analytics, channel_id=channel_id,
                subscriber_count=subscriber_count, today=_today(), warnings=warnings,
            ),
        }
    # RPM denominator: views over the SAME clamped window as the revenue, taken
    # from the day series already fetched (rows on/before revenue_complete_until)
    # — an honest denominator with no extra upstream query. NOT an API metric.
    revenue = float(totals.get("estimatedRevenue", 0.0))
    return {
        "status": "ok",
        "currency": CURRENCY,
        "revenue": {
            "estimated_revenue": revenue,
            "estimated_ad_revenue": float(totals.get("estimatedAdRevenue", 0.0)),
            "estimated_premium_revenue": float(
                totals.get("estimatedRedPartnerRevenue", 0.0)
            ),
            "rpm": compute_rpm(revenue, revenue_window_views),
            "cpm": float(totals.get("cpm", 0.0)),
            "playback_based_cpm": float(totals.get("playbackBasedCpm", 0.0)),
            "monetized_playbacks": int(totals.get("monetizedPlaybacks", 0)),
            "revenue_complete_until": period.revenue_end.isoformat(),
        },
    }


def _ypp_progress(
    *,
    analytics: AnalyticsClient,
    channel_id: str,
    subscriber_count: int,
    today: date,
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    """Both YPP tiers; watch hours use the long-form proxy, labeled approximate."""
    from datetime import timedelta

    watch_hours = 0.0
    try:
        raw = analytics.query(
            channel_id=channel_id,
            metrics=["estimatedMinutesWatched"],
            dimensions=[],
            start_date=(today - timedelta(days=365)).isoformat(),
            end_date=(today - timedelta(days=1)).isoformat(),
            filters="creatorContentType==VIDEO_ON_DEMAND",
        )
        totals = totals_from(raw["columns"], raw["rows"])
        watch_hours = minutes_to_hours(float(totals.get("estimatedMinutesWatched", 0.0)))
    except UpstreamError as exc:
        warnings.append(
            {"section": "ypp_progress", "code": "upstream_error", "message": exc.message}
        )
    return {
        "subscribers": {
            "current": subscriber_count,
            "required_full": 1000,
            "required_fan_funding": 500,
        },
        "long_form_watch_hours_365d": {
            "current": watch_hours,
            "required_full": 4000,
            "required_fan_funding": 3000,
            "approximate": True,
        },
    }


def run_get_channel_report(
    *,
    deps: ServiceDeps,
    channel: str,
    period: str = "28d",
    start_date: str | None = None,
    end_date: str | None = None,
    granularity: str = "auto",
    actor: tuple[str, str],
) -> ToolResult:
    # Validate the period BEFORE charging quota (mirror get_portfolio_report): an
    # invalid period must return validation_error without burning analytics units.
    try:
        resolved = resolve_period(
            preset=period, start_date=start_date, end_date=end_date,
            granularity=granularity, today=_today(),
        )
    except ValidationError as exc:
        return to_tool_error(exc)

    try:
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(
            deps, cfg, tool=_TOOL, api="analytics"
        )
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    analytics = deps.analytics_for(cfg.alias)
    youtube = deps.youtube_for(cfg.alias)
    warnings: list[dict[str, str]] = []

    try:
        day_raw = analytics.query(
            channel_id=cfg.channel_id,
            metrics=list(_SERIES_METRICS),
            dimensions=["day"],
            start_date=resolved.start.isoformat(),
            end_date=resolved.end.isoformat(),
        )
    except UpstreamError as exc:
        return to_tool_error(exc)  # totals+series are the report's spine: fatal

    # Totals from the day rows (sums), plus averageViewDuration in one extra
    # no-dimension query folded into the same section.
    sums: dict[str, float] = dict.fromkeys(_SERIES_METRICS, 0.0)
    idx = {name: i for i, name in enumerate(day_raw["columns"])}
    for row in day_raw["rows"]:
        for metric in _SERIES_METRICS:
            if metric in idx:
                sums[metric] += row[idx[metric]]
    # Views restricted to the revenue-complete window (revenue_start..revenue_end),
    # for an honest RPM denominator that matches the clamped revenue window. The
    # day series always spans the whole period, so filtering its rows on/before
    # revenue_complete_until needs no extra upstream query.
    day_col = idx.get("day", 0)
    views_col = idx.get("views")
    revenue_window_views = 0
    if views_col is not None:
        try:
            for row in day_raw["rows"]:
                if date.fromisoformat(str(row[day_col])) <= resolved.revenue_end:
                    revenue_window_views += int(row[views_col])
        except ValueError as exc:
            # A malformed day cell from upstream is a bad upstream response, not
            # an internal bug: classify it as upstream_error instead of letting
            # the bare ValueError escape as a -32603 internal error.
            return to_tool_error(
                UpstreamError(
                    operation="youtubeAnalytics.reports.query",
                    http_status=502,
                    message=f"malformed day value in analytics series: {exc}",
                )
            )
    avd_raw = try_section(
        warnings, "totals",
        lambda: analytics.query(
            channel_id=cfg.channel_id, metrics=["averageViewDuration"], dimensions=[],
            start_date=resolved.start.isoformat(), end_date=resolved.end.isoformat(),
        ),
    )
    if avd_raw is not None:
        sums.update(totals_from(avd_raw["columns"], avd_raw["rows"]))
    totals = _totals_block(sums)

    # The guard above only runs when a views column is present; bucket_series
    # re-parses the same cells unconditionally, so it needs its own mapping.
    try:
        series = bucket_series(
            columns=day_raw["columns"], rows=day_raw["rows"],
            granularity=resolved.granularity,
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    lifetime_raw = try_section(warnings, "lifetime", youtube.get_channel_statistics)
    lifetime = (
        {
            "views": lifetime_raw["view_count"],
            "subscribers": lifetime_raw["subscriber_count"],
            "video_count": lifetime_raw["video_count"],
        }
        if lifetime_raw is not None
        else {}
    )
    title = lifetime_raw["title"] if lifetime_raw is not None else ""

    # Monetization is resolved first: the per-item ``estimated_revenue``
    # enrichment on top_videos/content_type is unlocked ONLY when the monetary
    # status is "ok" (scope present, non-empty clamped window, revenue query
    # succeeded) — the spec ties the optional revenue column to
    # ``monetization.status == "ok"``.
    monetization = _monetization_block(
        deps=deps, alias=cfg.alias, channel_id=cfg.channel_id, period=resolved,
        subscriber_count=int(lifetime.get("subscribers", 0)),
        revenue_window_views=revenue_window_views, warnings=warnings,
    )
    monetized = monetization["status"] == "ok"

    top_raw = try_section(
        warnings, "top_videos",
        lambda: analytics.query(
            channel_id=cfg.channel_id,
            metrics=list(_TOP_VIDEO_METRICS),
            dimensions=["video"],
            start_date=resolved.start.isoformat(), end_date=resolved.end.isoformat(),
            sort="-views", max_results=10,
        ),
    )
    # Scope-gated revenue-sorted per-video list (spec data source c). A 403 on
    # this optional sub-query degrades to ``None`` inside ``_revenue_query`` and
    # never breaks the base by-views list.
    top_rev_raw = (
        _revenue_query(
            analytics, channel_id=cfg.channel_id, period=resolved,
            metrics=[*_TOP_VIDEO_METRICS, "estimatedRevenue"], dimensions=["video"],
            sort="-estimatedRevenue", max_results=10,
        )
        if monetized
        else None
    )
    top_videos = (
        _shape_top_videos(top_raw, top_rev_raw, youtube, warnings) if top_raw else {}
    )

    traffic_raw = try_section(
        warnings, "traffic_sources",
        lambda: analytics.query(
            channel_id=cfg.channel_id,
            metrics=["views", "estimatedMinutesWatched"],
            dimensions=["insightTrafficSourceType"],
            start_date=resolved.start.isoformat(), end_date=resolved.end.isoformat(),
        ),
    )
    traffic_sources = (
        {
            "columns": ["source", "label", "views", "watch_hours"],
            "rows": [
                [r[0], r[1], int(r[2]), minutes_to_hours(float(r[3]))]
                for r in label_traffic_sources(traffic_raw["rows"])
            ],
        }
        if traffic_raw
        else {}
    )

    content_raw = try_section(
        warnings, "content_type",
        lambda: analytics.query(
            channel_id=cfg.channel_id,
            metrics=["views", "estimatedMinutesWatched"],
            dimensions=["creatorContentType"],
            start_date=resolved.start.isoformat(), end_date=resolved.end.isoformat(),
        ),
    )
    content_rev_raw = (
        _revenue_query(
            analytics, channel_id=cfg.channel_id, period=resolved,
            metrics=["estimatedRevenue"], dimensions=["creatorContentType"],
        )
        if monetized
        else None
    )
    content_type = _shape_content_type(content_raw, content_rev_raw)

    data: dict[str, Any] = {
        "channel": {"alias": cfg.alias, "channel_id": cfg.channel_id, "title": title},
        "period": resolved.as_block(),
        "totals": totals,
        "series": series,
        "top_videos": top_videos,
        "traffic_sources": traffic_sources,
        "content_type": content_type,
        "monetization": monetization,
        "lifetime": lifetime,
        "warnings": warnings,
    }
    return success_with_quota(data, outcome)


def _revenue_query(
    analytics: AnalyticsClient,
    *,
    channel_id: str,
    period: ResolvedPeriod,
    metrics: list[str],
    dimensions: list[str],
    sort: str | None = None,
    max_results: int | None = None,
) -> dict[str, Any] | None:
    """Run one OPTIONAL per-item monetary enrichment sub-query over the CLAMPED
    revenue window (``[revenue_start, revenue_end]``), priced in ``CURRENCY``.

    Callers gate this on ``monetization.status == "ok"`` (monetary scope present
    and a non-empty revenue window). A failure — including the 403 that maps to
    OAuthExpiredError upstream for a channel not in the YouTube Partner Program —
    returns ``None`` so the caller drops the optional ``estimated_revenue``
    enrichment without breaking the base section.
    """
    try:
        result: dict[str, Any] = analytics.query(
            channel_id=channel_id, metrics=metrics, dimensions=dimensions,
            start_date=period.revenue_start.isoformat(),
            end_date=period.revenue_end.isoformat(),
            sort=sort, max_results=max_results, currency=CURRENCY,
        )
    except UpstreamError:
        return None
    return result


def _shape_top_videos(
    top_raw: dict[str, Any],
    rev_raw: dict[str, Any] | None,
    youtube: YouTubeClient,
    warnings: list[dict[str, str]],
) -> dict[str, Any]:
    """Shape the top-by-views list, resolving titles in ONE batched videos.list.

    The batched id lookup reaches the ACTUAL top ids (by views AND by revenue) —
    paging recent uploads would miss older top performers. Title resolution
    stays failure-tolerant: an upstream failure degrades to a warning + empty
    titles. When ``rev_raw`` is present (monetized and the scope-gated revenue
    sub-query succeeded) each by-views row gains an ``estimated_revenue`` cell —
    null when the video is outside the top-by-revenue set — and a revenue-sorted
    ``by_revenue`` list (spec data source c) is attached.
    """
    view_rows = top_raw["rows"]
    rev_rows = rev_raw["rows"] if rev_raw is not None else []
    rev_video_col = 0
    rev_by_id: dict[str, float] = {}
    if rev_raw is not None:
        ridx = {name: i for i, name in enumerate(rev_raw["columns"])}
        rev_video_col = ridx.get("video", 0)
        rcol = ridx.get("estimatedRevenue")
        if rcol is not None:
            rev_by_id = {str(r[rev_video_col]): float(r[rcol]) for r in rev_rows}

    ids: list[str] = []
    seen: set[str] = set()
    for r in view_rows:
        vid = str(r[0])
        if vid not in seen:
            ids.append(vid)
            seen.add(vid)
    for r in rev_rows:
        vid = str(r[rev_video_col])
        if vid not in seen:
            ids.append(vid)
            seen.add(vid)
    titles: dict[str, str] = {}
    if ids:
        try:
            titles = youtube.get_video_titles(video_ids=ids)
        except UpstreamError as exc:
            warnings.append(
                {"section": "top_videos", "code": "upstream_error", "message": exc.message}
            )

    # A revenue sub-query that succeeded but returned ZERO rows carries no
    # per-video revenue: treat it like the enrichment being absent (no
    # estimated_revenue column, no by_revenue list) rather than emitting an
    # all-null column with no by_revenue key.
    monetized = rev_raw is not None and bool(rev_rows)
    columns = ["video_id", "title", "views", "watch_hours", "average_view_percentage"]
    if monetized:
        columns = [*columns, "estimated_revenue"]

    def _view_row(r: list[Any]) -> list[Any]:
        row: list[Any] = [
            r[0], titles.get(str(r[0]), ""), int(r[1]),
            minutes_to_hours(float(r[2])), float(r[3]),
        ]
        if monetized:
            row.append(rev_by_id.get(str(r[0])))
        return row

    out: dict[str, Any] = {"columns": columns, "rows": [_view_row(r) for r in view_rows]}
    if rev_raw is not None and rev_rows:
        ridx = {name: i for i, name in enumerate(rev_raw["columns"])}
        vcol = ridx.get("video", 0)
        views_col = ridx.get("views", 1)
        min_col = ridx.get("estimatedMinutesWatched", 2)
        avp_col = ridx.get("averageViewPercentage", 3)
        rcol = ridx.get("estimatedRevenue")
        out["by_revenue"] = {
            "columns": columns,
            "rows": [
                [
                    r[vcol], titles.get(str(r[vcol]), ""), int(r[views_col]),
                    minutes_to_hours(float(r[min_col])), float(r[avp_col]),
                    float(r[rcol]) if rcol is not None else None,
                ]
                for r in rev_rows
            ],
        }
    return out


def _shape_content_type(
    content_raw: dict[str, Any] | None, rev_raw: dict[str, Any] | None
) -> dict[str, Any]:
    """Content-type breakdown (Shorts / long-form / live) with OPTIONAL revenue.

    ``rev_raw`` (monetized and the scope-gated revenue sub-query succeeded) adds
    an ``estimated_revenue`` cell per content type; its absence leaves the base
    views/watch_hours breakdown untouched (spec: per-item revenue is optional).
    """
    if not content_raw:
        return {}
    rev_by_type: dict[str, float] = {}
    if rev_raw is not None:
        ridx = {name: i for i, name in enumerate(rev_raw["columns"])}
        tcol = ridx.get("creatorContentType", 0)
        rcol = ridx.get("estimatedRevenue")
        if rcol is not None:
            rev_by_type = {str(r[tcol]): float(r[rcol]) for r in rev_raw["rows"]}
    monetized = rev_raw is not None
    columns = ["type", "views", "watch_hours"]
    if monetized:
        columns = [*columns, "estimated_revenue"]
    rows: list[list[Any]] = []
    for r in content_raw["rows"]:
        row: list[Any] = [r[0], int(r[1]), minutes_to_hours(float(r[2]))]
        if monetized:
            row.append(rev_by_type.get(str(r[0])))
        rows.append(row)
    return {"columns": columns, "rows": rows}
