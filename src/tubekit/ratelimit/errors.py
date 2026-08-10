"""Rate-limit exception taxonomy (ADR D5; Plan 00 Seam 4).

``QuotaExceeded`` is raised by ``ratelimit.ledger.check_and_decrement`` and
re-exported from ``ledger.py``. It carries keyword fields (each a named
attribute) and a ``.payload`` property reconstructing the exact ADR D5 hard-fail
keys. Service-tier: no FastMCP imports.
"""

from __future__ import annotations

from typing import Any


class QuotaExceeded(Exception):
    """Raised when a bucket cannot fund the requested units (ADR D5 hard fail)."""

    def __init__(
        self,
        *,
        bucket_key: str,
        channels_sharing_bucket: list[str],
        units_required: int,
        units_remaining: int,
        quota_per_day: int,
        reset_at_unix: int,
        retry_after_seconds: int,
        suggestion: str,
    ) -> None:
        self.bucket_key = bucket_key
        self.channels_sharing_bucket = channels_sharing_bucket
        self.units_required = units_required
        self.units_remaining = units_remaining
        self.quota_per_day = quota_per_day
        self.reset_at_unix = reset_at_unix
        self.retry_after_seconds = retry_after_seconds
        self.suggestion = suggestion
        super().__init__(f"quota exceeded for bucket {bucket_key!r}")

    @property
    def payload(self) -> dict[str, Any]:
        """The exact ADR D5 hard-fail payload (keys verbatim)."""
        return {
            "bucket_key": self.bucket_key,
            "channels_sharing_bucket": self.channels_sharing_bucket,
            "units_required": self.units_required,
            "units_remaining": self.units_remaining,
            "quota_per_day": self.quota_per_day,
            "reset_at_unix": self.reset_at_unix,
            "retry_after_seconds": self.retry_after_seconds,
            "suggestion": self.suggestion,
        }
