from __future__ import annotations

import hashlib
import json

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit import clock
from tubekit.audit.events import video_uploaded
from tubekit.audit.log import (
    GENESIS_PREV_HASH,
    AuditRow,
    append_event,
    canonical_json,
    compute_row_hash,
)


def _all_rows(engine: Engine) -> list[dict[str, object]]:
    with engine.connect() as conn:
        result = conn.execute(
            text(
                "SELECT seq, occurred_at, event_type, channel_alias, channel_id, "
                "actor_type, actor_id, payload_json, prev_hash, row_hash "
                "FROM audit_events ORDER BY seq"
            )
        )
        return [dict(r._mapping) for r in result]


def test_genesis_constant_is_64_zeroes() -> None:
    assert GENESIS_PREV_HASH == "0" * 64
    assert len(GENESIS_PREV_HASH) == 64


def test_canonical_json_is_deterministic_and_sorted() -> None:
    a = canonical_json({"b": 2, "a": 1, "nested": {"y": 1, "x": 2}})
    b = canonical_json({"a": 1, "nested": {"x": 2, "y": 1}, "b": 2})
    assert a == b
    assert a == '{"a":1,"b":2,"nested":{"x":2,"y":1}}'
    # no spaces after separators (compact form mandated by ADR D3)
    assert ", " not in a
    assert ": " not in a


def test_first_append_uses_genesis_prev_hash(engine: Engine) -> None:
    et, payload = video_uploaded(
        video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
    )
    row = append_event(
        engine,
        event_type=et,
        payload=payload,
        actor_type="stdio",
        actor_id="local",
        channel_alias="alpha",
        channel_id="UC1234567890",
        occurred_at=1_700_000_000_000_000_000,
    )
    assert isinstance(row, AuditRow)
    assert row.seq == 1
    assert row.prev_hash == GENESIS_PREV_HASH


def test_occurred_at_defaults_to_clock_now_nanos(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # When occurred_at is omitted it defaults to tubekit.clock.now_nanos() (Seam 1).
    fixed = 1_700_000_000_123_456_789
    monkeypatch.setattr(clock, "now_nanos", lambda: fixed)
    et, payload = video_uploaded(
        video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
    )
    row = append_event(engine, event_type=et, payload=payload)  # no occurred_at, no actor
    assert row.occurred_at == fixed
    # actor defaults per Seam 1
    assert row.actor_type == "stdio"
    assert row.actor_id == "local"
    assert row.channel_alias is None
    assert row.channel_id is None


def test_system_actor_type_is_accepted(engine: Engine) -> None:
    # 'system' is a canonical actor_type (contract item 11); the free-TEXT column
    # and append_event both accept it.
    et, payload = video_uploaded(
        video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
    )
    row = append_event(
        engine, event_type=et, payload=payload, actor_type="system", actor_id="local",
        occurred_at=1,
    )
    assert row.actor_type == "system"


def test_row_hash_matches_independent_recomputation(engine: Engine) -> None:
    et, payload = video_uploaded(
        video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
    )
    occurred = 1_700_000_000_000_000_000
    row = append_event(
        engine,
        event_type=et,
        payload=payload,
        actor_type="stdio",
        actor_id="local",
        channel_alias="alpha",
        channel_id="UC1234567890",
        occurred_at=occurred,
    )
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    attribution = json.dumps(
        {
            "actor_type": "stdio",
            "actor_id": "local",
            "channel_alias": "alpha",
            "channel_id": "UC1234567890",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    expected = hashlib.sha256(
        f"{GENESIS_PREV_HASH}|{row.seq}|{occurred}|{et.value}|{attribution}|{canonical}".encode()
    ).hexdigest()
    assert row.row_hash == expected


def test_chain_links_prev_to_previous_row_hash(engine: Engine) -> None:
    occurred = 1_700_000_000_000_000_000
    et, payload = video_uploaded(
        video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
    )
    r1 = append_event(
        engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
        channel_alias="alpha", channel_id="UC1234567890", occurred_at=occurred,
    )
    et2, payload2 = video_uploaded(
        video_id="v2", idempotency_key="k2", ai_disclosure=True, video_sha256="b" * 64
    )
    r2 = append_event(
        engine, event_type=et2, payload=payload2, actor_type="stdio", actor_id="local",
        channel_alias="alpha", channel_id="UC1234567890", occurred_at=occurred + 1,
    )
    assert r2.seq == 2
    assert r2.prev_hash == r1.row_hash


def test_payload_is_stored_as_canonical_json(engine: Engine) -> None:
    append_event(
        engine,
        event_type=video_uploaded(
            video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
        )[0],
        payload={"b": 2, "a": 1},
        actor_type="stdio",
        actor_id="local",
        channel_alias=None,
        channel_id=None,
        occurred_at=1,
    )
    rows = _all_rows(engine)
    assert rows[0]["payload_json"] == '{"a":1,"b":2}'


def test_compute_row_hash_is_pure() -> None:
    kwargs = dict(
        prev_hash=GENESIS_PREV_HASH, seq=1, occurred_at=10, event_type="video.uploaded",
        actor_type="stdio", actor_id="local", channel_alias="alpha",
        channel_id="UC1234567890", canonical='{"a":1}',
    )
    h1 = compute_row_hash(**kwargs)  # type: ignore[arg-type]
    h2 = compute_row_hash(**kwargs)  # type: ignore[arg-type]
    assert h1 == h2
    assert len(h1) == 64


def test_compute_row_hash_covers_attribution() -> None:
    # Changing any attribution component changes the hash (audit finding #2).
    base = dict(
        prev_hash=GENESIS_PREV_HASH, seq=1, occurred_at=10, event_type="video.uploaded",
        actor_type="stdio", actor_id="local", channel_alias="alpha",
        channel_id="UC1234567890", canonical='{"a":1}',
    )
    baseline = compute_row_hash(**base)  # type: ignore[arg-type]
    for field, mutated in [
        ("actor_type", "system"),
        ("actor_id", "attacker"),
        ("channel_alias", "other"),
        ("channel_id", "UC0"),
    ]:
        assert compute_row_hash(**{**base, field: mutated}) != baseline  # type: ignore[arg-type]


def test_append_is_constant_query_count(engine: Engine) -> None:
    # Structural proof of O(1): appending row #2 issues no full scan. We count
    # statements executed through the connection during a single append.
    occurred = 1_700_000_000_000_000_000
    et, payload = video_uploaded(
        video_id="v1", idempotency_key="k1", ai_disclosure=True, video_sha256="a" * 64
    )
    append_event(
        engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
        channel_alias="alpha", channel_id="UC1234567890", occurred_at=occurred,
    )

    from typing import Any

    from sqlalchemy import event as sa_event

    statements: list[str] = []

    def _before(
        conn: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        context: Any,
        executemany: bool,
    ) -> None:
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _before)
    try:
        append_event(
            engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
            channel_alias="alpha", channel_id="UC1234567890", occurred_at=occurred + 1,
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", _before)

    # One tail SELECT + one INSERT (BEGIN IMMEDIATE / COMMIT are driver-level, not
    # surfaced here). No SELECT touches more than the single tail row.
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    inserts = [s for s in statements if s.lstrip().upper().startswith("INSERT")]
    assert len(selects) == 1
    assert len(inserts) == 1
    assert "LIMIT 1" in selects[0].upper()
