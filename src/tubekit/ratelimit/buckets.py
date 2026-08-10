"""Bucket-key resolution and LA-day boundary helpers (ADR D5).

A physical quota bucket is keyed ``gcp-<project>#<api>`` where ``<api>`` is
``data`` (YouTube Data v3) or ``analytics`` (YouTube Analytics). The logical
day boundary is **midnight America/Los_Angeles** — Google's published quota
reset time — not UTC. Reset itself is lazy and lives in ``ledger.py``; this
module only computes LA calendar dates and the next LA midnight.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from tubekit.models.cfg import ChannelConfig

_LA = ZoneInfo("America/Los_Angeles")


def bucket_key(channel: ChannelConfig, *, api: Literal["data", "analytics"]) -> str:
    """Resolve the physical bucket key for a channel and API surface (Plan 00 Seam 5).

    Returns e.g. ``'gcp-<project>#data'`` or ``'gcp-<project>#analytics'`` (D5
    glossary). The physical bucket is keyed by the channel's ``gcp_project_id``
    because quota is metered per GCP project, not per logical channel.
    """
    return f"gcp-{channel.gcp_project_id}#{api}"


def bucket_for(channel: ChannelConfig) -> str:
    """Convenience alias for the Data v3 bucket (``bucket_key(channel, api="data")``).

    Plan 05's server healthz calls ``quota.bucket_for(cfg)``; this is the only
    name that surface needs (Plan 00 Seam 5).
    """
    return bucket_key(channel, api="data")


def la_date_for_unix(now_unix: int) -> str:
    """Return the ``YYYY-MM-DD`` America/Los_Angeles calendar date for a unix ts."""
    return datetime.fromtimestamp(now_unix, tz=UTC).astimezone(_LA).strftime("%Y-%m-%d")


def next_la_midnight_unix(now_unix: int) -> int:
    """Unix timestamp of the next America/Los_Angeles midnight after ``now_unix``."""
    local = datetime.fromtimestamp(now_unix, tz=UTC).astimezone(_LA)
    next_midnight = (local + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return int(next_midnight.timestamp())
