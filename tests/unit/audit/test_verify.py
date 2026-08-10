from __future__ import annotations

import sqlite3

import pytest
from sqlalchemy.engine import Engine

from tubekit.audit.events import segment_sealed, video_uploaded
from tubekit.audit.log import append_event, compute_row_hash
from tubekit.audit.verify import VerifyResult, verify_chain


def _append_n(engine: Engine, n: int, start_occurred: int = 1) -> None:
    for i in range(n):
        et, payload = video_uploaded(
            video_id=f"v{i}", idempotency_key=f"k{i}", ai_disclosure=True,
            video_sha256=f"{i:064d}",
        )
        append_event(
            engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
            channel_alias="alpha", channel_id="UC1234567890", occurred_at=start_occurred + i,
        )


def _db_path(engine: Engine) -> str:
    # sqlite+pysqlite:///<path>
    return engine.url.database or ""


def _tamper_payload(engine: Engine, seq: int, new_payload_json: str) -> None:
    """Simulate file-level tampering by editing the row after disabling triggers.

    Models an attacker editing state.db directly; the live engine's RAISE triggers
    would otherwise (correctly) refuse this.
    """
    path = _db_path(engine)
    raw = sqlite3.connect(path)
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        raw.execute(
            "UPDATE audit_events SET payload_json = ? WHERE seq = ?", (new_payload_json, seq)
        )
        raw.commit()
    finally:
        raw.close()


def _tamper_column(engine: Engine, seq: int, column: str, new_value: str) -> None:
    """Simulate file-level tampering of a single column (triggers disabled).

    ``column`` is supplied from a fixed test allow-list, never user input.
    """
    path = _db_path(engine)
    raw = sqlite3.connect(path)
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        raw.execute(
            f"UPDATE audit_events SET {column} = ? WHERE seq = ?", (new_value, seq)
        )
        raw.commit()
    finally:
        raw.close()


def _rewrite_tail_self_consistent(engine: Engine, start_seq: int, fake_prev: str) -> None:
    """Rewrite every row >= start_seq into a self-consistent fabricated chain.

    Models the unkeyed-SHA-256 attacker of verify.py's docstring: with file-level
    write access they recompute each row_hash, so the tail links perfectly to the
    fabricated ``fake_prev`` anchor instead of to the last sealed row.
    """
    path = _db_path(engine)
    raw = sqlite3.connect(path)
    raw.row_factory = sqlite3.Row
    try:
        raw.execute("DROP TRIGGER IF EXISTS audit_events_no_update")
        rows = raw.execute(
            "SELECT * FROM audit_events WHERE seq >= ? ORDER BY seq", (start_seq,)
        ).fetchall()
        prev = fake_prev
        for r in rows:
            rh = compute_row_hash(
                prev_hash=prev, seq=int(r["seq"]), occurred_at=int(r["occurred_at"]),
                event_type=str(r["event_type"]), actor_type=str(r["actor_type"]),
                actor_id=str(r["actor_id"]),
                channel_alias=r["channel_alias"], channel_id=r["channel_id"],
                canonical=str(r["payload_json"]),
            )
            raw.execute(
                "UPDATE audit_events SET prev_hash = ?, row_hash = ? WHERE seq = ?",
                (prev, rh, int(r["seq"])),
            )
            prev = rh
        raw.commit()
    finally:
        raw.close()


def test_trust_seals_checks_the_seam_between_seal_and_live_tail(engine: Engine) -> None:
    """A rewritten live tail must not pass just because the sealed segment does.

    The first row after ``trusted_through`` must link to the last sealed row's
    row_hash; accepting its stored prev_hash blindly lets an attacker replace the
    whole unsealed tail with a self-consistent chain that --trust-seals reports OK
    while a full walk reports divergence.
    """
    from tubekit.audit.seal import compute_segment_master_hash

    _append_n(engine, 4)
    seg_hash = compute_segment_master_hash(engine, from_seq=1, to_seq=4)
    et, payload = segment_sealed(
        segment_index=0, from_seq=1, to_seq=4, row_count=4,
        segment_master_hash=seg_hash, export_path="audit_seg_0.jsonl.zst",
    )
    append_event(
        engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
        channel_alias=None, channel_id=None, occurred_at=100,
    )
    _append_n(engine, 3, start_occurred=200)  # live tail seq 6,7,8

    _rewrite_tail_self_consistent(engine, start_seq=5, fake_prev="ab" * 32)

    # The full walk catches it at the seam (seq 5 no longer links to row 4)...
    assert verify_chain(engine).ok is False
    # ...and the short-circuit must catch the same tamper, not report OK.
    sc = verify_chain(engine, trust_seals=True)
    assert sc.ok is False
    assert sc.first_divergent_seq == 5


@pytest.mark.parametrize(
    ("column", "new_value"),
    [
        ("actor_type", "system"),
        ("actor_id", "attacker"),
        ("channel_alias", "other-channel"),
        ("channel_id", "UC0000000000"),
    ],
)
def test_tampered_attribution_column_detected(
    engine: Engine, column: str, new_value: str
) -> None:
    """Re-attributing an action (who/which-channel) must break the chain.

    The hash material must cover actor_type/actor_id/channel_alias/channel_id, so that
    file-level rewriting of any attribution column is caught by verify_chain — the very
    non-repudiation guarantee verify claims. Regression for audit finding #2 (2026-06-15).
    """
    _append_n(engine, 5)
    _tamper_column(engine, seq=3, column=column, new_value=new_value)
    result = verify_chain(engine)
    assert result.ok is False
    assert result.first_divergent_seq == 3


def test_empty_chain_verifies_ok(engine: Engine) -> None:
    result = verify_chain(engine)
    assert isinstance(result, VerifyResult)
    assert result.ok is True
    assert result.first_divergent_seq is None
    assert result.rows_checked == 0


def test_intact_chain_verifies_ok(engine: Engine) -> None:
    _append_n(engine, 5)
    result = verify_chain(engine)
    assert result.ok is True
    assert result.rows_checked == 5
    assert result.first_divergent_seq is None


def test_tampered_payload_detected_at_correct_seq(engine: Engine) -> None:
    _append_n(engine, 5)
    _tamper_payload(engine, seq=3, new_payload_json='{"tampered":true}')
    result = verify_chain(engine)
    assert result.ok is False
    assert result.first_divergent_seq == 3


def test_verify_range_with_from_and_to_seq(engine: Engine) -> None:
    _append_n(engine, 10)
    # Tamper seq 7; verifying only 1..5 should pass, 1..10 should fail at 7.
    _tamper_payload(engine, seq=7, new_payload_json='{"x":1}')
    assert verify_chain(engine, from_seq=1, to_seq=5).ok is True
    full = verify_chain(engine, from_seq=1, to_seq=10)
    assert full.ok is False
    assert full.first_divergent_seq == 7


def test_verify_short_circuits_sealed_segment(engine: Engine) -> None:
    # Append 4 rows, then a seal event whose segment_master_hash covers seq 1..4.
    _append_n(engine, 4)
    # Compute the real master hash of the segment we just wrote, via seal helper.
    from tubekit.audit.seal import compute_segment_master_hash

    seg_hash = compute_segment_master_hash(engine, from_seq=1, to_seq=4)
    et, payload = segment_sealed(
        segment_index=0, from_seq=1, to_seq=4, row_count=4,
        segment_master_hash=seg_hash, export_path="audit_seg_0.jsonl.zst",
    )
    append_event(
        engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
        channel_alias=None, channel_id=None, occurred_at=100,
    )
    _append_n(engine, 3, start_occurred=200)  # live tail seq 6,7,8

    # A full verify walks everything and is ok.
    full = verify_chain(engine)
    assert full.ok is True

    # With short-circuit enabled, sealed rows 1..4 are trusted via the seal event,
    # and only seq >= 5 (the seal row itself) onward are re-hashed.
    sc = verify_chain(engine, trust_seals=True)
    assert sc.ok is True
    assert sc.rows_checked < full.rows_checked


def test_short_circuit_still_catches_tamper_in_live_tail(engine: Engine) -> None:
    _append_n(engine, 4)
    from tubekit.audit.seal import compute_segment_master_hash

    seg_hash = compute_segment_master_hash(engine, from_seq=1, to_seq=4)
    et, payload = segment_sealed(
        segment_index=0, from_seq=1, to_seq=4, row_count=4,
        segment_master_hash=seg_hash, export_path="audit_seg_0.jsonl.zst",
    )
    append_event(
        engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
        channel_alias=None, channel_id=None, occurred_at=100,
    )
    _append_n(engine, 3, start_occurred=200)
    _tamper_payload(engine, seq=7, new_payload_json='{"evil":1}')
    sc = verify_chain(engine, trust_seals=True)
    assert sc.ok is False
    assert sc.first_divergent_seq == 7


def test_short_circuit_detects_tampered_sealed_segment(engine: Engine) -> None:
    # If a sealed row is altered, the recomputed master hash no longer matches the
    # seal event's stored segment_master_hash -> divergence at the seal boundary.
    _append_n(engine, 4)
    from tubekit.audit.seal import compute_segment_master_hash

    seg_hash = compute_segment_master_hash(engine, from_seq=1, to_seq=4)
    et, payload = segment_sealed(
        segment_index=0, from_seq=1, to_seq=4, row_count=4,
        segment_master_hash=seg_hash, export_path="audit_seg_0.jsonl.zst",
    )
    append_event(
        engine, event_type=et, payload=payload, actor_type="stdio", actor_id="local",
        channel_alias=None, channel_id=None, occurred_at=100,
    )
    _tamper_payload(engine, seq=2, new_payload_json='{"evil":1}')
    sc = verify_chain(engine, trust_seals=True)
    assert sc.ok is False
    # Reported at the seal event seq (the point where the trust assertion fails).
    assert sc.first_divergent_seq == 5
