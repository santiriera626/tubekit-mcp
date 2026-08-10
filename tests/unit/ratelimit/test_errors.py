from __future__ import annotations

from tubekit.ratelimit.errors import QuotaExceeded


def _exc() -> QuotaExceeded:
    return QuotaExceeded(
        bucket_key="gcp-proj#data",
        channels_sharing_bucket=["alpha", "beta"],
        units_required=1600,
        units_remaining=320,
        quota_per_day=10000,
        reset_at_unix=1748563200,
        retry_after_seconds=59400,
        suggestion="Wait for the LA-midnight reset or use a different gcp_project.",
    )


def test_named_attributes_are_exposed() -> None:
    exc = _exc()
    assert exc.bucket_key == "gcp-proj#data"
    assert exc.channels_sharing_bucket == ["alpha", "beta"]
    assert exc.units_required == 1600
    assert exc.units_remaining == 320  # Plan 04 reads this attribute directly
    assert exc.quota_per_day == 10000
    assert exc.reset_at_unix == 1748563200
    assert exc.retry_after_seconds == 59400
    assert exc.suggestion.startswith("Wait")


def test_payload_carries_exact_d5_keys() -> None:
    payload = _exc().payload
    assert set(payload) == {
        "bucket_key",
        "channels_sharing_bucket",
        "units_required",
        "units_remaining",
        "quota_per_day",
        "reset_at_unix",
        "retry_after_seconds",
        "suggestion",
    }


def test_reexported_from_ledger() -> None:
    from tubekit.ratelimit.ledger import QuotaExceeded as LedgerQuotaExceeded

    assert LedgerQuotaExceeded is QuotaExceeded
