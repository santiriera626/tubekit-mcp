from __future__ import annotations

import time

from tubekit import clock


def test_now_unix_is_seconds_and_int() -> None:
    before = int(time.time())
    value = clock.now_unix()
    after = int(time.time())
    assert isinstance(value, int)
    assert before <= value <= after


def test_now_nanos_is_nanoseconds_and_int() -> None:
    before = time.time_ns()
    value = clock.now_nanos()
    after = time.time_ns()
    assert isinstance(value, int)
    assert before <= value <= after


def test_nanos_is_three_orders_larger_than_seconds() -> None:
    # nanoseconds must be ~1e9 larger than seconds for the same instant.
    secs = clock.now_unix()
    nanos = clock.now_nanos()
    assert nanos // 1_000_000_000 >= secs - 1
