from __future__ import annotations

import threading
from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.db import make_engine, transaction
from tubekit.ratelimit.ledger import (
    QuotaExceeded,
    check_and_decrement,
    ensure_bucket,
)


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def _seed(engine, *, used: int) -> None:  # type: ignore[no-untyped-def]
    with transaction(engine) as conn:
        conn.execute(
            text(
                """
                INSERT INTO quota_buckets
                (bucket_key, quota_per_day, units_used, last_reset_at_la_date)
                VALUES ('gcp-proj#data', 10000, :u, '2025-05-29')
                """
            ),
            {"u": used},
        )


def test_decrement_charges_units_and_writes_ledger(engine) -> None:  # type: ignore[no-untyped-def]
    _seed(engine, used=0)
    outcome = check_and_decrement(
        engine,
        bucket_key="gcp-proj#data",
        channel_alias="alpha",
        tool="upload_video",
        units=1600,
        now_unix=1748503800,
    )
    assert outcome.allowed is True
    assert outcome.units_remaining == 8400
    assert outcome.quota_warning is None  # 8400 >= 2000
    with engine.connect() as conn:
        used = conn.execute(
            text("SELECT units_used FROM quota_buckets WHERE bucket_key='gcp-proj#data'")
        ).scalar_one()
        ledger_rows = conn.execute(
            text("SELECT COUNT(*) FROM quota_ledger WHERE units > 0")
        ).scalar_one()
    assert used == 1600
    assert ledger_rows == 1


def test_soft_warning_below_2000_remaining(engine) -> None:  # type: ignore[no-untyped-def]
    _seed(engine, used=8500)  # 1500 remaining
    outcome = check_and_decrement(
        engine,
        bucket_key="gcp-proj#data",
        channel_alias="alpha",
        tool="get_video_status",
        units=1,
        now_unix=1748503800,
    )
    assert outcome.allowed is True
    assert outcome.units_remaining == 1499
    assert outcome.quota_warning is not None
    assert outcome.quota_warning["remaining"] == 1499
    assert "reset_at_unix" in outcome.quota_warning


def test_hard_fail_raises_quota_exceeded(engine) -> None:  # type: ignore[no-untyped-def]
    _seed(engine, used=9680)  # 320 remaining
    with pytest.raises(QuotaExceeded) as exc:
        check_and_decrement(
            engine,
            bucket_key="gcp-proj#data",
            channel_alias="alpha",
            tool="upload_video",
            units=1600,
            now_unix=1748503800,
            channels_sharing_bucket=["alpha", "beta"],
        )
    payload = exc.value.payload
    assert payload["bucket_key"] == "gcp-proj#data"
    assert payload["units_required"] == 1600
    assert payload["units_remaining"] == 320
    assert payload["quota_per_day"] == 10000
    assert payload["channels_sharing_bucket"] == ["alpha", "beta"]
    assert "reset_at_unix" in payload
    assert "retry_after_seconds" in payload
    assert "suggestion" in payload
    # No units were charged on the failed attempt.
    with engine.connect() as conn:
        used = conn.execute(
            text("SELECT units_used FROM quota_buckets WHERE bucket_key='gcp-proj#data'")
        ).scalar_one()
    assert used == 9680


def test_ensure_bucket_seeds_once_and_is_idempotent(engine) -> None:  # type: ignore[no-untyped-def]
    ensure_bucket(engine, bucket_key="gcp-seed#data", quota_per_day=10000)
    # A second call must not overwrite a running units_used.
    with transaction(engine) as conn:
        conn.execute(
            text("UPDATE quota_buckets SET units_used = 42 WHERE bucket_key='gcp-seed#data'")
        )
    ensure_bucket(engine, bucket_key="gcp-seed#data", quota_per_day=10000)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT quota_per_day, units_used FROM quota_buckets "
                "WHERE bucket_key='gcp-seed#data'"
            )
        ).one()
    assert row.quota_per_day == 10000
    assert row.units_used == 42


def test_ensure_bucket_follows_a_changed_quota_limit(engine) -> None:  # type: ignore[no-untyped-def]
    """A granted quota increase must reach the bucket, not freeze at first-seeder.

    The bucket row is the source of truth check_and_decrement reads, and it is
    keyed per GCP project. With ON CONFLICT DO NOTHING, whatever limit the FIRST
    channel declared was permanent: raising quota_per_day in config after
    Google granted an extension had no effect at all, silently.
    """
    ensure_bucket(engine, bucket_key="gcp-seed#data", quota_per_day=10000)
    with transaction(engine) as conn:
        conn.execute(
            text("UPDATE quota_buckets SET units_used = 42 WHERE bucket_key='gcp-seed#data'")
        )
    ensure_bucket(engine, bucket_key="gcp-seed#data", quota_per_day=50000)
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT quota_per_day, units_used FROM quota_buckets "
                "WHERE bucket_key='gcp-seed#data'"
            )
        ).one()
    assert row.quota_per_day == 50000
    # The running usage is never clobbered by a limit change.
    assert row.units_used == 42


def test_unseeded_bucket_is_a_clear_contract_error(engine) -> None:  # type: ignore[no-untyped-def]
    """A call site that skipped ensure_bucket must get an actionable error,
    not a raw sqlalchemy NoResultFound surfacing as -32603."""
    with pytest.raises(RuntimeError, match="ensure_bucket"):
        check_and_decrement(
            engine,
            bucket_key="gcp-never-seeded#data",
            channel_alias="alpha",
            tool="get_video_status",
            units=1,
            now_unix=1748503800,
        )


def test_decrement_defaults_now_unix_to_clock(engine) -> None:  # type: ignore[no-untyped-def]
    # Seed with today's LA date so the lazy reset does not trigger, then call
    # without now_unix so the clock.now_unix() default branch is exercised.
    from tubekit import clock
    from tubekit.ratelimit.buckets import la_date_for_unix

    today = la_date_for_unix(clock.now_unix())
    with transaction(engine) as conn:
        conn.execute(
            text(
                "INSERT INTO quota_buckets "
                "(bucket_key, quota_per_day, units_used, last_reset_at_la_date) "
                "VALUES ('gcp-proj#data', 10000, 0, :d)"
            ),
            {"d": today},
        )
    outcome = check_and_decrement(
        engine,
        bucket_key="gcp-proj#data",
        channel_alias="alpha",
        tool="get_video_status",
        units=1,
    )
    assert outcome.allowed is True
    assert outcome.units_remaining == 9999


def test_concurrent_decrements_cannot_both_pass(engine) -> None:  # type: ignore[no-untyped-def]
    # Only 1600 remaining; two uploads each need 1600.
    _seed(engine, used=8400)
    results: list[bool] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def worker() -> None:
        barrier.wait()
        try:
            out = check_and_decrement(
                engine,
                bucket_key="gcp-proj#data",
                channel_alias="alpha",
                tool="upload_video",
                units=1600,
                now_unix=1748503800,
            )
            results.append(out.allowed)
        except QuotaExceeded:
            results.append(False)
        except BaseException as e:  # pragma: no cover - surfaced via assertion
            errors.append(e)

    t1, t2 = threading.Thread(target=worker), threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, errors
    assert results.count(True) == 1
    assert results.count(False) == 1
    with engine.connect() as conn:
        used = conn.execute(
            text("SELECT units_used FROM quota_buckets WHERE bucket_key='gcp-proj#data'")
        ).scalar_one()
    assert used == 10000  # exactly one upload charged
