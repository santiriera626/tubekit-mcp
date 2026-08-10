from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.db import make_engine, transaction
from tubekit.ratelimit.ledger import check_and_decrement


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def _seed_bucket(engine, *, used: int, la_date: str) -> None:  # type: ignore[no-untyped-def]
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO quota_buckets
                (bucket_key, quota_per_day, units_used, last_reset_at_la_date)
                VALUES ('gcp-proj#data', 10000, :used, :d)
                """
            ),
            {"used": used, "d": la_date},
        )


def test_lazy_reset_on_new_la_day(engine) -> None:  # type: ignore[no-untyped-def]
    # Bucket last reset on 2025-05-28; first request happens on 2025-05-29 LA.
    _seed_bucket(engine, used=9000, la_date="2025-05-28")
    # 1748503800 -> LA 2025-05-29 (see test_buckets)
    outcome = check_and_decrement(
        engine,
        bucket_key="gcp-proj#data",
        channel_alias="alpha",
        tool="get_video_status",
        units=1,
        now_unix=1748503800,
    )
    assert outcome.allowed is True
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT units_used, last_reset_at_la_date FROM quota_buckets "
                "WHERE bucket_key='gcp-proj#data'"
            )
        ).one()
    # Zeroed then this single unit charged -> 1.
    assert row.units_used == 1
    assert row.last_reset_at_la_date == "2025-05-29"
    # A quota.reset ledger row was appended.
    with engine.connect() as conn:
        resets = conn.execute(
            text("SELECT COUNT(*) FROM quota_ledger WHERE units < 0")
        ).scalar_one()
    assert resets == 1


def test_no_reset_within_same_la_day(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_bucket(engine, used=10, la_date="2025-05-28")
    # 1748500200 -> LA 2025-05-28 (still same day)
    check_and_decrement(
        engine,
        bucket_key="gcp-proj#data",
        channel_alias="alpha",
        tool="get_video_status",
        units=1,
        now_unix=1748500200,
    )
    with engine.connect() as conn:
        resets = conn.execute(
            text("SELECT COUNT(*) FROM quota_ledger WHERE units < 0")
        ).scalar_one()
    assert resets == 0


def test_lazy_reset_survives_an_exhausted_request(engine) -> None:  # type: ignore[no-untyped-def]
    """The mid-transaction commit before the raise — the subtlest code in the
    ledger — was never exercised: every exceeded-path test seeded today's date.

    First request of a new LA day asks for more than the whole daily quota: the
    request is refused, but the new-day reset must be COMMITTED anyway, or the
    next (fundable) request re-runs the reset and the ledger loses the day
    boundary row."""
    from tubekit.ratelimit.ledger import QuotaExceeded

    _seed_bucket(engine, used=9000, la_date="2025-05-28")
    with pytest.raises(QuotaExceeded) as exc:
        check_and_decrement(
            engine,
            bucket_key="gcp-proj#data",
            channel_alias="alpha",
            tool="upload_video",
            units=20000,  # > quota_per_day: unfundable even on a fresh day
            now_unix=1748503800,  # LA 2025-05-29 00:30 — a new day
        )
    # The refusal reports the POST-reset remaining, not yesterday's leftovers.
    assert exc.value.payload["units_remaining"] == 10000
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT units_used, last_reset_at_la_date FROM quota_buckets "
                "WHERE bucket_key='gcp-proj#data'"
            )
        ).one()
        resets = conn.execute(
            text("SELECT COUNT(*) FROM quota_ledger WHERE tool='quota.reset'")
        ).scalar_one()
    # The reset itself was committed even though the request was refused.
    assert row.units_used == 0
    assert row.last_reset_at_la_date == "2025-05-29"
    assert resets == 1
