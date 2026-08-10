from __future__ import annotations

from tubekit.idempotency.errors import IdempotencyConflict


def _exc() -> IdempotencyConflict:
    return IdempotencyConflict(
        channel_alias="alpha",
        idempotency_key="demo-track-04",
        stored_video_sha256="ab" * 32,
        submitted_video_sha256="cd" * 32,
        stored_created_at_unix=1748460000,
    )


def test_named_attributes_are_exposed() -> None:
    exc = _exc()
    assert exc.channel_alias == "alpha"
    assert exc.idempotency_key == "demo-track-04"
    assert exc.stored_video_sha256 == "ab" * 32
    assert exc.submitted_video_sha256 == "cd" * 32
    assert exc.stored_created_at_unix == 1748460000


def test_payload_carries_exact_d6_keys() -> None:
    payload = _exc().payload
    assert set(payload) == {
        "channel_alias",
        "idempotency_key",
        "stored_video_sha256",
        "submitted_video_sha256",
        "stored_created_at_unix",
    }


def test_reexported_from_ledger() -> None:
    from tubekit.idempotency.ledger import IdempotencyConflict as LedgerConflict

    assert LedgerConflict is IdempotencyConflict
