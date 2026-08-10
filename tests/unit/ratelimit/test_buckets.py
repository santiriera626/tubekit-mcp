from __future__ import annotations

from tubekit.models.cfg import ChannelConfig
from tubekit.ratelimit.buckets import (
    bucket_for,
    bucket_key,
    la_date_for_unix,
    next_la_midnight_unix,
)


def _channel(**overrides: object) -> ChannelConfig:
    base: dict[str, object] = {
        "alias": "demo",
        "channel_id": "UC_music_001",
        "gcp_project_id": "demo-project-prod",
        "scopes": ["youtube.upload"],
        "quota_per_day": 10000,
    }
    base.update(overrides)
    return ChannelConfig(**base)  # type: ignore[arg-type]


def test_bucket_key_data_suffix() -> None:
    assert bucket_key(_channel(), api="data") == "gcp-demo-project-prod#data"


def test_bucket_key_analytics_suffix() -> None:
    assert bucket_key(_channel(), api="analytics") == "gcp-demo-project-prod#analytics"


def test_bucket_for_is_data_alias() -> None:
    ch = _channel()
    assert bucket_for(ch) == bucket_key(ch, api="data") == "gcp-demo-project-prod#data"


def test_la_date_uses_los_angeles_timezone() -> None:
    # 2025-05-29T06:30:00Z is 2025-05-28 23:30 PDT (UTC-7) -> still LA "2025-05-28"
    assert la_date_for_unix(1748500200) == "2025-05-28"
    # 2025-05-29T07:30:00Z is 2025-05-29 00:30 PDT -> LA day has rolled over
    assert la_date_for_unix(1748503800) == "2025-05-29"


def test_next_la_midnight_is_after_now_and_lands_on_midnight() -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = 1748503800  # 2025-05-29 00:30 PDT
    nxt = next_la_midnight_unix(now)
    assert nxt > now
    local = datetime.fromtimestamp(nxt, tz=ZoneInfo("America/Los_Angeles"))
    assert (local.hour, local.minute, local.second) == (0, 0, 0)


def test_la_date_in_winter_distinguishes_pst_from_a_hardcoded_offset() -> None:
    """Both prior pinned instants fall in PDT, so a regression replacing
    ZoneInfo with a fixed UTC-7 passed the whole suite while misdating every
    reset in the 23:00-00:00 window for the eight PST months — real quota
    drift against Google's published boundary."""
    # 2026-01-15 23:30 PST (UTC-8) == 2026-01-16 07:30 UTC. A fixed UTC-7
    # would read 00:30 on the 16th and roll the day early.
    assert la_date_for_unix(1768548600) == "2026-01-15"


def test_next_la_midnight_across_the_spring_forward() -> None:
    # 2026-03-08 01:30 PST, half an hour before the 02:00->03:00 skip: the next
    # midnight is 2026-03-09 00:00 PDT — a 23-hour civil day. Wall-clock
    # arithmetic that assumes 24h days lands an hour off in either direction.
    assert next_la_midnight_unix(1772962200) == 1773039600


def test_next_la_midnight_across_the_fall_back() -> None:
    # 2026-11-01 00:30 PDT, before the 02:00->01:00 repeat: the next midnight is
    # 2026-11-02 00:00 PST — a 25-hour civil day.
    assert next_la_midnight_unix(1793518200) == 1793606400


def test_la_date_on_both_dst_transition_days() -> None:
    assert la_date_for_unix(1772962200) == "2026-03-08"
    assert la_date_for_unix(1793518200) == "2026-11-01"
