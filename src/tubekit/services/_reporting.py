"""Pure helpers for the report services (spec 2026-07-10, ADR §3.10).

Period resolution, client-side series bucketing (the Analytics API has NO week
dimension — weekly/monthly buckets are aggregated here from day rows), monetary
scope detection, and static traffic-source labels. No I/O beyond the token-store
read in ``has_monetary_scope`` and whatever callable ``try_section`` wraps for a
caller; the pure helpers are deterministic and unit-tested in isolation.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError
from tubekit.upstream.errors import UpstreamError

# Every monetary analytics query and every currency field in the reports uses
# this. Three services each declared their own.
CURRENCY = "USD"
MONETARY_SCOPE_URL = "https://www.googleapis.com/auth/yt-analytics-monetary.readonly"

# The Analytics API holds no channel data before YouTube existed; "lifetime"
# without a better anchor (video publishedAt, channel creation) starts here.
_LIFETIME_FLOOR = date(2005, 2, 14)

_PRESET_DAYS = {"7d": 7, "28d": 28, "90d": 90, "365d": 365}

# Revenue rows lag ~2 days; clamp monetary sub-queries to today-3 so a partial
# tail never reads as a revenue crash (spec: revenue_complete_until).
_REVENUE_LAG_DAYS = 3

# insightTrafficSourceType enum -> human label. Agents must not parrot raw
# enums like NO_LINK_OTHER at the operator; unknown/new enums fall back to raw.
TRAFFIC_SOURCE_LABELS: dict[str, str] = {
    "ADVERTISING": "Advertising",
    "CAMPAIGN_CARD": "Claimed-content campaign card",
    "END_SCREEN": "Video end screen",
    "EXT_URL": "External website",
    "HASHTAGS": "Hashtag page",
    "IMMERSIVE_LIVE": "Live tab",
    "NO_LINK_EMBEDDED": "Embedded player",
    "NO_LINK_OTHER": "Direct or unknown",
    "NOTIFICATION": "Notification",
    "PLAYLIST": "Playlist",
    "PRODUCT_PAGE": "Product page",
    "PROMOTED": "Promoted content",
    "RELATED_VIDEO": "Suggested video",
    "SHORTS": "Shorts feed",
    "SHORTS_CONTENT_LINKS": "Shorts content link",
    "SOUND_PAGE": "Sound page",
    "SUBSCRIBER": "Subscriber feed",
    "VIDEO_REMIXES": "Remixed video",
    "YT_CHANNEL": "Channel page",
    "YT_OTHER_PAGE": "Other YouTube page",
    "YT_PLAYLIST_PAGE": "Playlist page",
    "YT_SEARCH": "YouTube search",
}


@dataclass(frozen=True)
class ResolvedPeriod:
    """A fully resolved reporting window (all dates inclusive)."""

    preset: str
    start: date
    end: date
    granularity: str  # "day" | "week" | "month"
    revenue_start: date
    revenue_end: date
    prior_start: date
    prior_end: date

    @property
    def revenue_window_empty(self) -> bool:
        """True when the whole window lies inside the ~3-day revenue lag.

        The monetary clamp (``revenue_end = min(end, today - 3)``) can push
        ``revenue_end`` before ``revenue_start`` for a custom window entirely
        within the lag (e.g. start=end=yesterday). No finalized revenue day
        exists in that window, so services skip the monetary query entirely.
        """
        return self.revenue_start > self.revenue_end

    def as_block(self) -> dict[str, Any]:
        # ``revenue_complete_until`` is the last day with finalized revenue in
        # the window; an empty revenue window (fully inside the lag) has none,
        # reported as ``null`` rather than a date earlier than ``start``.
        return {
            "preset": self.preset,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "granularity": self.granularity,
            "revenue_complete_until": (
                None if self.revenue_window_empty else self.revenue_end.isoformat()
            ),
        }


def resolve_period(
    *,
    preset: str,
    start_date: str | None,
    end_date: str | None,
    granularity: str,
    today: date,
    lifetime_start: date | None = None,
) -> ResolvedPeriod:
    """Resolve preset/explicit dates into a concrete window.

    Explicit dates override the preset (preset becomes "custom"). The window end
    defaults to the last complete day (today - 1: the Analytics API silently
    truncates to complete days). Auto granularity: day <=31d, week <=182d,
    month beyond.
    """
    if granularity not in ("auto", "day", "week", "month"):
        raise ValidationError(
            f"unknown granularity {granularity!r}", details={"granularity": granularity}
        )
    last_complete = today - timedelta(days=1)
    if start_date is not None or end_date is not None:
        if start_date is None or end_date is None:
            raise ValidationError(
                "start_date and end_date must be provided together",
                details={"start_date": start_date, "end_date": end_date},
            )
        start = date.fromisoformat(start_date)
        end = min(date.fromisoformat(end_date), last_complete)
        resolved_preset = "custom"
    elif preset == "lifetime":
        start = lifetime_start or _LIFETIME_FLOOR
        end = last_complete
        resolved_preset = preset
    else:
        days = _PRESET_DAYS.get(preset)
        if days is None:
            raise ValidationError(f"unknown period preset {preset!r}", details={"period": preset})
        end = last_complete
        start = end - timedelta(days=days - 1)
        resolved_preset = preset
    if start > end:
        raise ValidationError(
            "start_date must not be after end_date",
            details={"start": start.isoformat(), "end": end.isoformat()},
        )

    span_days = (end - start).days + 1
    if granularity == "auto":
        granularity = "day" if span_days <= 31 else ("week" if span_days <= 182 else "month")

    revenue_end = min(end, today - timedelta(days=_REVENUE_LAG_DAYS))
    prior_end = start - timedelta(days=1)
    prior_start = prior_end - timedelta(days=span_days - 1)
    return ResolvedPeriod(
        preset=resolved_preset,
        start=start,
        end=end,
        granularity=granularity,
        revenue_start=start,
        revenue_end=revenue_end,
        prior_start=prior_start,
        prior_end=prior_end,
    )


def bucket_series(
    *, columns: list[str], rows: list[list[Any]], granularity: str
) -> dict[str, Any]:
    """Aggregate a day-dimension result into week/month buckets client-side.

    Assumes ``columns[0] == "day"`` (ISO dates) and every other column numeric
    and additive — the report services only put additive metrics in series.
    """
    out_columns = ["bucket_start", *columns[1:]]
    if granularity == "day":
        return {"columns": out_columns, "rows": rows}
    buckets: dict[date, list[float]] = {}
    for row in rows:
        # A malformed day cell is upstream's bug, not ours: channel_report already
        # classifies exactly this as a 502 before its own aggregation loop, and an
        # unguarded parse here contradicted that from two lines away — same cell,
        # one path answering `upstream_error` and the other a bare ValueError with
        # no envelope at all.
        try:
            day = date.fromisoformat(str(row[0]))
        except ValueError as exc:
            raise UpstreamError(
                operation="youtubeAnalytics.reports.query",
                http_status=502,
                message=f"malformed day value in analytics series: {exc}",
            ) from exc
        if granularity == "week":
            anchor = day - timedelta(days=day.weekday())  # Monday
        else:  # month
            anchor = day.replace(day=1)
        acc = buckets.setdefault(anchor, [0] * (len(columns) - 1))
        for i, value in enumerate(row[1:]):
            acc[i] += value
    return {
        "columns": out_columns,
        "rows": [[anchor.isoformat(), *vals] for anchor, vals in sorted(buckets.items())],
    }


def has_monetary_scope(deps: ServiceDeps, alias: str) -> bool:
    """True when the stored credential was bootstrapped with the monetary scope.

    Stored scopes are what was REQUESTED at bootstrap; Google may grant a
    subset, so callers must still degrade gracefully on a monetary-query 403.
    """
    cred = deps.token_store.get(alias)
    return cred is not None and MONETARY_SCOPE_URL in cred.scopes


def compute_rpm(revenue: float, views: int) -> float | None:
    """Effective RPM (revenue per mille views). NOT an API metric — computed."""
    if views <= 0:
        return None
    return round(revenue / views * 1000, 2)


def minutes_to_hours(minutes: float) -> float:
    return round(minutes / 60, 1)


def label_traffic_sources(rows: list[list[Any]]) -> list[list[Any]]:
    """Insert the human label after the raw enum in each traffic-source row."""
    return [
        [row[0], TRAFFIC_SOURCE_LABELS.get(str(row[0]), str(row[0])), *row[1:]]
        for row in rows
    ]


def totals_from(columns: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    """Zip a no-dimension (single-row) Analytics result into {metric: value}."""
    if not rows:
        return {}
    return dict(zip(columns, rows[0], strict=True))


def try_section(
    warnings: list[dict[str, str]], section: str, fn: Callable[[], Any]
) -> Any:
    """Run one report section; a failure becomes a warning, not a dead report."""
    try:
        return fn()
    except UpstreamError as exc:
        warnings.append(
            {"section": section, "code": "upstream_error", "message": exc.message}
        )
        return None
