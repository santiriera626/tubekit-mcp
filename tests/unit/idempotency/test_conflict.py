from __future__ import annotations

from pathlib import Path

import pytest

from tubekit.db import make_engine
from tubekit.idempotency.ledger import IdempotencyConflict, lookup, store


@pytest.fixture
def engine(migrate_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    db_path = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db_path))
    migrate_db(db_path)
    return make_engine(str(db_path))


def test_same_key_different_hash_raises_conflict(engine) -> None:  # type: ignore[no-untyped-def]
    store(
        engine,
        channel_alias="alpha",
        idempotency_key="demo-track-04",
        video_sha256="ab" * 32,
        tool="upload_video",
        result_json="{}",
        now_unix=1748460000,
    )
    with pytest.raises(IdempotencyConflict) as exc:
        lookup(
            engine,
            channel_alias="alpha",
            idempotency_key="demo-track-04",
            video_sha256="cd" * 32,
            now_unix=1748503800,
        )
    payload = exc.value.payload
    assert payload["channel_alias"] == "alpha"
    assert payload["idempotency_key"] == "demo-track-04"
    assert payload["stored_video_sha256"] == "ab" * 32
    assert payload["submitted_video_sha256"] == "cd" * 32
    assert payload["stored_created_at_unix"] == 1748460000
    # Plan 00 Seam 7: payload carries exactly the 5 D6 keys (no extra "message").
    assert set(payload) == {
        "channel_alias",
        "idempotency_key",
        "stored_video_sha256",
        "submitted_video_sha256",
        "stored_created_at_unix",
    }
    # Named attributes are available directly too (Plan 04 / Plan 05).
    assert exc.value.submitted_video_sha256 == "cd" * 32
