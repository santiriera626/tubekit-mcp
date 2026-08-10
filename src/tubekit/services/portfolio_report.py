"""run_get_portfolio_report — the flagship weekly portfolio view (spec 2026-07-10).

One row per channel: totals + period-over-period deltas. NO time series (trends
live one drill-down below in get_channel_report). channels=None enumerates all
registered aliases, filtered by the calling HTTP token's stamped TokenScope so
a channel-scoped token can never read another channel's stats. Per-channel
failures are isolated into failures[]; the envelope fails only when EVERY
channel fails. Revenue figures are estimated ad + Premium revenue and charge
3 units per channel iterated, against each channel's own #analytics bucket.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from tubekit.models.envelope import (
    ErrorCode,
    ToolError,
    ToolResult,
    ToolResultFailure,
)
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
    compute_rpm,
    has_monetary_scope,
    minutes_to_hours,
    resolve_period,
    totals_from,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import OAuthExpiredError, UpstreamError

if TYPE_CHECKING:  # types only; no runtime import (D10-safe, mirrors deps.py)
    from tubekit.upstream.analytics_client import AnalyticsClient

_TOOL = "get_portfolio_report"

# Per-error-type remedies (spec 2026-07-10, owner-approved deviation): the
# failures[].remedy is derived from the caught error CLASS, not from a
# non-existent ``error.details['remedy']`` key (upstream errors never carry one).
_REMEDY_OAUTH = "Re-run `tubekit setup-channel` for this channel to refresh its OAuth grant."
_REMEDY_QUOTA = "Daily analytics quota is exhausted for this channel; retry after the quota resets."
_REMEDY_VALIDATION = "Channel is not registered; check the alias and retry."
_REMEDY_UPSTREAM = "Upstream request failed; retry shortly or check the channel's API status."

_TOTALS_METRICS = [
    "views", "engagedViews", "estimatedMinutesWatched",
    "subscribersGained", "subscribersLost",
]
_COLUMNS = [
    "alias", "views", "views_delta_pct", "watch_hours", "subscribers_net",
    "estimated_revenue", "revenue_delta_pct", "rpm", "monetization_status",
]


def _today() -> date:
    return date.today()


def _remedy_for(exc: Exception) -> str:
    """Map a caught per-channel error to an actionable operator remedy.

    Order matters: ``OAuthExpiredError`` is an ``UpstreamError`` subclass, so the
    OAuth branch must precede the generic upstream fallback (spec deviation).
    """
    if isinstance(exc, ChannelOAuthExpired | OAuthExpiredError):
        return _REMEDY_OAUTH
    if isinstance(exc, QuotaExceeded):
        return _REMEDY_QUOTA
    if isinstance(exc, ValidationError):
        return _REMEDY_VALIDATION
    return _REMEDY_UPSTREAM


def _delta_pct(current: float, prior: float) -> float | None:
    if prior <= 0:
        return None
    return round((current - prior) / prior * 100, 1)


def _window_totals(
    analytics: AnalyticsClient, channel_id: str, start: date, end: date
) -> dict[str, Any]:
    raw = analytics.query(
        channel_id=channel_id, metrics=list(_TOTALS_METRICS), dimensions=[],
        start_date=start.isoformat(), end_date=end.isoformat(),
    )
    return totals_from(raw["columns"], raw["rows"])


def _revenue_query(
    analytics: AnalyticsClient, channel_id: str, start: date, end: date
) -> tuple[list[str], list[list[Any]]]:
    raw = analytics.query(
        channel_id=channel_id, metrics=["estimatedRevenue"], dimensions=[],
        start_date=start.isoformat(), end_date=end.isoformat(), currency=CURRENCY,
    )
    return raw["columns"], raw["rows"]


def _revenue_window_views(
    analytics: AnalyticsClient, channel_id: str, start: date, end: date
) -> int:
    """Views over the CLAMPED revenue window — the honest RPM denominator.

    Matches get_channel_report: RPM divides clamped-window revenue by
    clamped-window views (dividing by FULL-window views understates RPM ~7% at
    28d, ~29% at 7d). One extra analytics query, issued only for monetized
    channels (ADR §3.10: the fixed quota cost of 3 approximates the variable
    real query count).
    """
    raw = analytics.query(
        channel_id=channel_id, metrics=["views"], dimensions=[],
        start_date=start.isoformat(), end_date=end.isoformat(),
    )
    return int(totals_from(raw["columns"], raw["rows"]).get("views", 0))


def _ypp_row(deps: ServiceDeps, alias: str, channel_id: str) -> dict[str, Any] | None:
    try:
        subs = deps.youtube_for(alias).get_channel_statistics()["subscriber_count"]
        raw = deps.analytics_for(alias).query(
            channel_id=channel_id, metrics=["estimatedMinutesWatched"], dimensions=[],
            start_date=(_today() - timedelta(days=365)).isoformat(),
            end_date=(_today() - timedelta(days=1)).isoformat(),
            filters="creatorContentType==VIDEO_ON_DEMAND",
        )
        hours = minutes_to_hours(
            float(totals_from(raw["columns"], raw["rows"]).get("estimatedMinutesWatched", 0.0))
        )
        return {"alias": alias, "subscribers": int(subs), "subscribers_required": 1000,
                "long_form_watch_hours_365d": hours, "watch_hours_required": 4000}
    except UpstreamError:
        return None


def _channel_summary(
    deps: ServiceDeps, alias: str, resolved: ResolvedPeriod
) -> dict[str, Any]:
    """One channel's row data. Raises domain errors; caller isolates them."""
    cfg = resolve_channel(deps, alias)
    oauth_preflight(deps, cfg)
    outcome = charge_quota(
        deps, cfg, tool=_TOOL, api="analytics"
    )
    analytics = deps.analytics_for(cfg.alias)

    # For a "lifetime" window the prior window lands in the pre-YouTube void
    # (~1983); period-over-period deltas are meaningless there, so the prior
    # totals + revenue queries are skipped entirely and the deltas report null.
    is_lifetime = resolved.preset == "lifetime"
    current = _window_totals(analytics, cfg.channel_id, resolved.start, resolved.end)
    prior = (
        {}
        if is_lifetime
        else _window_totals(analytics, cfg.channel_id, resolved.prior_start, resolved.prior_end)
    )

    revenue: float | None = None
    revenue_delta: float | None = None
    rpm: float | None = None
    monetization_status = "no_monetary_scope"
    if has_monetary_scope(deps, alias):
        if resolved.revenue_window_empty:
            # Whole window inside the ~3-day revenue lag: no finalized revenue
            # day exists, so skip the guaranteed-failing monetary query. Revenue
            # and RPM stay None — there is no RPM at all for an empty window.
            monetization_status = "no_revenue_data"
        else:
            try:
                rev_now = totals_from(
                    *_revenue_query(
                        analytics, cfg.channel_id, resolved.revenue_start, resolved.revenue_end
                    )
                )
                rev_prior = (
                    {}
                    if is_lifetime
                    else totals_from(
                        *_revenue_query(
                            analytics, cfg.channel_id, resolved.prior_start, resolved.prior_end
                        )
                    )
                )
            except UpstreamError:
                # Includes OAuthExpiredError (403): a monetary-scope 403 means the
                # channel is not in YPP, NOT a dead grant — degrade, never OAUTH.
                rev_now = {}
                rev_prior = {}
            if rev_now:
                revenue = float(rev_now.get("estimatedRevenue", 0.0))
                # Honest RPM denominator: views over the SAME clamped revenue
                # window as the revenue figure (matches get_channel_report), not
                # the full window — one extra query, monetized channels only. Its
                # failure must NOT drop the revenue that already succeeded: keep
                # the revenue, null only the RPM (its denominator is unavailable).
                try:
                    revenue_views: int | None = _revenue_window_views(
                        analytics, cfg.channel_id, resolved.revenue_start, resolved.revenue_end
                    )
                except UpstreamError:
                    revenue_views = None
                rpm = compute_rpm(revenue, revenue_views) if revenue_views is not None else None
                revenue_delta = (
                    None
                    if is_lifetime
                    else _delta_pct(revenue, float(rev_prior.get("estimatedRevenue", 0.0)))
                )
                monetization_status = "ok"
            else:
                monetization_status = "no_revenue_data"

    ypp = _ypp_row(deps, alias, cfg.channel_id) if monetization_status != "ok" else None

    gained = int(current.get("subscribersGained", 0))
    lost = int(current.get("subscribersLost", 0))
    return {
        "row": [
            alias,
            int(current.get("views", 0)),
            _delta_pct(float(current.get("views", 0)), float(prior.get("views", 0))),
            minutes_to_hours(float(current.get("estimatedMinutesWatched", 0.0))),
            gained - lost,
            revenue,
            revenue_delta,
            rpm,
            monetization_status,
        ],
        "ypp": ypp,
        "quota_warning": outcome.quota_warning,
    }


def run_get_portfolio_report(
    *,
    deps: ServiceDeps,
    channels: list[str] | None = None,
    period: str = "28d",
    start_date: str | None = None,
    end_date: str | None = None,
    actor: tuple[str, str],
) -> ToolResult:
    try:
        resolved = resolve_period(
            preset=period, start_date=start_date, end_date=end_date,
            granularity="day", today=_today(),
        )
    except ValidationError as exc:
        return to_tool_error(exc)

    # Enumerate: explicit list, else all registered — ALWAYS filtered by the
    # stamped token scope (None = unscoped caller: stdio or wildcard token).
    aliases = channels if channels is not None else list(deps.registry.aliases())
    scope = deps.token_scope
    if scope is not None:
        aliases = [a for a in aliases if scope.allows(channel=a, tool=_TOOL)]
    if not aliases:
        return to_tool_error(
            ValidationError("no channels to report on", details={"channels": channels})
        )

    rows: list[list[Any]] = []
    ypp_rows: list[list[Any]] = []
    failures: list[dict[str, Any]] = []
    quota_warnings: list[dict[str, Any]] = []
    for alias in aliases:
        try:
            summary = _channel_summary(deps, alias, resolved)
        except (ValidationError, ChannelOAuthExpired, QuotaExceeded, UpstreamError) as exc:
            failure = to_tool_error(exc)
            failures.append({
                "alias": alias,
                "code": failure.error.code.value,
                "message": failure.error.message,
                "remedy": _remedy_for(exc),
            })
            continue
        rows.append(summary["row"])
        if summary["quota_warning"] is not None:
            quota_warnings.append(summary["quota_warning"])
        if summary["ypp"] is not None:
            y = summary["ypp"]
            ypp_rows.append([
                y["alias"], y["subscribers"], y["subscribers_required"],
                y["long_form_watch_hours_365d"], y["watch_hours_required"],
            ])

    if not rows:
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.UPSTREAM_ERROR,
                message="every channel in the portfolio failed",
                details={"channels_failed": len(failures), "failures": failures},
            )
        )

    idx = {c: i for i, c in enumerate(_COLUMNS)}
    monetized = [r for r in rows if r[idx["monetization_status"]] == "ok"]
    totals = {
        "views": sum(int(r[idx["views"]]) for r in rows),
        "watch_hours": round(sum(float(r[idx["watch_hours"]]) for r in rows), 1),
        "subscribers_net": sum(int(r[idx["subscribers_net"]]) for r in rows),
        "estimated_revenue": round(
            sum(float(r[idx["estimated_revenue"]] or 0.0) for r in monetized), 2
        ),
        "currency": CURRENCY,
        "channels_ok": len(rows),
        "channels_failed": len(failures),
        "monetized_channels": len(monetized),
    }
    period_block = resolved.as_block()
    period_block.pop("granularity")  # portfolio has no series
    period_block["prior_start"] = resolved.prior_start.isoformat()
    period_block["prior_end"] = resolved.prior_end.isoformat()
    data: dict[str, Any] = {
        "period": period_block,
        "channels": {"columns": list(_COLUMNS), "rows": rows},
        "totals": totals,
        "ypp_progress": {
            "columns": ["alias", "subscribers", "subscribers_required",
                        "long_form_watch_hours_365d", "watch_hours_required"],
            "rows": ypp_rows,
        },
        "failures": failures,
    }
    # Surface a quota warning the same way channel/video reports do: charge_quota
    # runs once per channel here, so report the most urgent (lowest remaining).
    return success_with_quota(
        data,
        None,
        warning=(
            min(quota_warnings, key=lambda w: w["remaining"]) if quota_warnings else None
        ),
    )
