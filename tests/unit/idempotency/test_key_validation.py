from __future__ import annotations

import pytest

from tubekit.idempotency.ledger import InvalidIdempotencyKey, validate_key


@pytest.mark.parametrize(
    "key",
    [
        "abcdefgh",  # exactly 8
        "demo-batch-2026-05-28-track-04",
        "A" * 128,  # exactly 128
        "under_score-and-dash-123",
    ],
)
def test_valid_keys_pass(key: str) -> None:
    validate_key(key)  # must not raise


@pytest.mark.parametrize(
    "key",
    [
        "short",  # < 8
        "A" * 129,  # > 128
        "has space",
        "has/slash",
        "emoji-\U0001f600",
        "punctuation!",
        "",
    ],
)
def test_invalid_keys_rejected(key: str) -> None:
    with pytest.raises(InvalidIdempotencyKey):
        validate_key(key)
