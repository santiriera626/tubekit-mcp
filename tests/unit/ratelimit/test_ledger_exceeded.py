from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text

from tubekit.db import make_engine, transaction
from tubekit.ratelimit.ledger import QuotaExceeded, check_and_decrement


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


def test_quota_exceeded_appends_audit_event(engine) -> None:  # type: ignore[no-untyped-def]
    _seed(engine, used=9680)
    with pytest.raises(QuotaExceeded):
        check_and_decrement(
            engine,
            bucket_key="gcp-proj#data",
            channel_alias="alpha",
            tool="upload_video",
            units=1600,
            now_unix=1748503800,
        )
    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT event_type, payload_json FROM audit_events "
                "WHERE event_type='rate_limit.quota_exceeded'"
            )
        ).one()
    payload = json.loads(row.payload_json)
    assert payload["bucket_key"] == "gcp-proj#data"
    assert payload["tool"] == "upload_video"
    assert payload["units_required"] == 1600
    assert payload["units_remaining"] == 320
    assert payload["quota_per_day"] == 10000
