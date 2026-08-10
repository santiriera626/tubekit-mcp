"""run_get_video_report — per-video deep dive (spec 2026-07-10).

Read-only; charges a fixed 5 units against the #analytics bucket.
period="lifetime" (the default) starts the window at the video's publishedAt.
The monetization block shares the channel report's status enum but omits
ypp_progress (a channel-level concept). The full retention curve is
deliberately excluded — use get_analytics with dimensions=elapsedVideoTimeRatio.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any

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

_TOOL = "get_video_report"

_SERIES_METRICS = [
    "views", "engagedViews", "estimatedMinutesWatched",
    "likes", "comments", "shares", "subscribersGained",
]
_ISO8601_DURATION = re.compile(
    r"^PT(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?$"
)


def _today() -> date:
    return date.today()


def _duration_seconds(iso: str) -> int:
    m = _ISO8601_DURATION.match(iso)
    if m is None:
        return 0
    return (
        int(m.group("h") or 0) * 3600
        + int(m.group("m") or 0) * 60
        + int(m.group("s") or 0)
    )


def run_get_video_report(
    *,
    deps: ServiceDeps,
    channel: str,
    video_id: str,
    period: str = "lifetime",
    start_date: str | None = None,
    end_date: str | None = None,
    granularity: str = "auto",
    actor: tuple[str, str],
) -> ToolResult:
    try:
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
    except (ValidationError, ChannelOAuthExpired) as exc:
        return to_tool_error(exc)

    youtube = deps.youtube_for(cfg.alias)
    analytics = deps.analytics_for(cfg.alias)
    warnings: list[dict[str, str]] = []

    try:
        details = youtube.get_video_details(video_id=video_id)
    except UpstreamError as exc:  # includes NotFound
        return to_tool_error(exc)

    snippet = details.get("snippet", {})
    stats = details.get("statistics", {})
    status = details.get("status", {})
    published_at = str(snippet.get("publishedAt", ""))
    published_date: date | None = None
    if published_at:
        try:
            published_date = datetime.fromisoformat(
                published_at.replace("Z", "+00:00")
            ).date()
        except ValueError:
            # A malformed publishedAt from upstream is a bad upstream response,
            # not an internal bug: classify it as upstream_error instead of
            # letting the bare ValueError escape as a -32603 internal error.
            return to_tool_error(
                UpstreamError(
                    operation="youtube.videos.list",
                    http_status=502,
                    message=f"malformed publishedAt from upstream: {published_at!r}",
                )
            )

    # Validate the period BEFORE charging quota (mirror get_portfolio_report): an
    # invalid period must return validation_error without burning analytics units.
    try:
        resolved = resolve_period(
            preset=period, start_date=start_date, end_date=end_date,
            granularity=granularity, today=_today(), lifetime_start=published_date,
        )
    except ValidationError as exc:
        return to_tool_error(exc)

    try:
        outcome = charge_quota(
            deps, cfg, tool=_TOOL, api="analytics"
        )
    except QuotaExceeded as exc:
        return to_tool_error(exc)

    vfilter = f"video=={video_id}"
    try:
        day_raw = analytics.query(
            channel_id=cfg.channel_id, metrics=list(_SERIES_METRICS),
            dimensions=["day"], filters=vfilter,
            start_date=resolved.start.isoformat(), end_date=resolved.end.isoformat(),
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    period_totals_raw = try_section(
        warnings, "period_stats",
        lambda: analytics.query(
            channel_id=cfg.channel_id,
            metrics=[*_SERIES_METRICS, "averageViewDuration", "averageViewPercentage"],
            dimensions=[], filters=vfilter,
            start_date=resolved.start.isoformat(), end_date=resolved.end.isoformat(),
        ),
    )
    raw_totals = (
        totals_from(period_totals_raw["columns"], period_totals_raw["rows"])
        if period_totals_raw
        else {}
    )
    period_stats = {
        "views": int(raw_totals.get("views", 0)),
        "engaged_views": int(raw_totals.get("engagedViews", 0)),
        "watch_hours": minutes_to_hours(float(raw_totals.get("estimatedMinutesWatched", 0.0))),
        "average_view_duration_seconds": float(raw_totals.get("averageViewDuration", 0.0)),
        "average_view_percentage": float(raw_totals.get("averageViewPercentage", 0.0)),
        "likes": int(raw_totals.get("likes", 0)),
        "comments": int(raw_totals.get("comments", 0)),
        "shares": int(raw_totals.get("shares", 0)),
        "subscribers_gained": int(raw_totals.get("subscribersGained", 0)),
    }

    traffic_raw = try_section(
        warnings, "traffic_sources",
        lambda: analytics.query(
            channel_id=cfg.channel_id, metrics=["views", "estimatedMinutesWatched"],
            dimensions=["insightTrafficSourceType"], filters=vfilter,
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

    monetization = _video_monetization(
        deps=deps, alias=cfg.alias, channel_id=cfg.channel_id,
        vfilter=vfilter, resolved=resolved,
    )

    # Pulled out of the literal below so a malformed day cell from upstream comes
    # back as a D8 envelope, the same treatment day_raw itself already gets. Left
    # inline it would have propagated out of the service entirely, leaning on
    # run_tool's last-resort handler instead of this layer's own contract.
    try:
        series = bucket_series(
            columns=day_raw["columns"], rows=day_raw["rows"],
            granularity=resolved.granularity,
        )
    except UpstreamError as exc:
        return to_tool_error(exc)

    data: dict[str, Any] = {
        "video": {
            "video_id": video_id,
            "title": snippet.get("title", ""),
            "published_at": published_at,
            "privacy_status": status.get("privacyStatus", ""),
            "duration_seconds": _duration_seconds(
                str(details.get("contentDetails", {}).get("duration", ""))
            ),
            "made_for_kids": bool(status.get("madeForKids", False)),
        },
        "period": resolved.as_block(),
        "lifetime": {
            "views": int(stats.get("viewCount", 0)),
            "likes": int(stats.get("likeCount", 0)),
            "comments": int(stats.get("commentCount", 0)),
        },
        "period_stats": period_stats,
        "series": series,
        "traffic_sources": traffic_sources,
        "monetization": monetization,
        "warnings": warnings,
    }
    return success_with_quota(data, outcome)


def _video_monetization(
    *, deps: ServiceDeps, alias: str, channel_id: str, vfilter: str, resolved: ResolvedPeriod
) -> dict[str, Any]:
    if not has_monetary_scope(deps, alias):
        return {
            "status": "no_monetary_scope",
            "currency": CURRENCY,
            "remedy": (
                "re-run `tubekit setup-channel` for this alias adding the "
                "yt-analytics-monetary.readonly scope"
            ),
        }
    if resolved.revenue_window_empty:
        # Window entirely inside the ~3-day revenue lag: the monetary query
        # would be a guaranteed 400 (revenue_start > revenue_end). Skip it and
        # report a lag-specific status, distinct from the not-in-YPP message.
        return {
            "status": "no_revenue_data",
            "currency": CURRENCY,
            "remedy": (
                "the requested window lies entirely within the ~3-day revenue "
                "reporting lag; widen the window to include older days"
            ),
        }
    analytics = deps.analytics_for(alias)
    try:
        raw = analytics.query(
            channel_id=channel_id,
            metrics=["estimatedRevenue", "cpm", "monetizedPlaybacks", "views"],
            dimensions=[], filters=vfilter,
            start_date=resolved.revenue_start.isoformat(),
            end_date=resolved.revenue_end.isoformat(),
            currency=CURRENCY,
        )
    except UpstreamError:
        return {
            "status": "no_revenue_data",
            "currency": CURRENCY,
            "remedy": (
                "channel is not in the YouTube Partner Program, or the granted "
                "consent lacks monetary scope"
            ),
        }
    totals = totals_from(raw["columns"], raw["rows"])
    if not totals:
        return {
            "status": "no_revenue_data",
            "currency": CURRENCY,
            "remedy": "no revenue rows for this video/window",
        }
    revenue = float(totals.get("estimatedRevenue", 0.0))
    views = int(totals.get("views", 0))
    return {
        "status": "ok",
        "currency": CURRENCY,
        "revenue": {
            "estimated_revenue": revenue,
            "rpm": compute_rpm(revenue, views),
            "cpm": float(totals.get("cpm", 0.0)),
            "monetized_playbacks": int(totals.get("monetizedPlaybacks", 0)),
            "revenue_complete_until": resolved.revenue_end.isoformat(),
        },
    }
