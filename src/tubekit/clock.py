"""Single source of truth for wall-clock time (Plan 00 seam 0).

The seconds/nanoseconds split is defined here and nowhere else: the audit log
(ADR D3 ``occurred_at``) uses nanoseconds; quota (D5) and idempotency (D6) use
seconds. Tests inject explicit integer timestamps; production omits the argument
and lets callers default to these functions.
"""

from __future__ import annotations

import time


def now_unix() -> int:
    """Current time in unix **seconds**. Used by quota (D5) and idempotency (D6)."""
    return int(time.time())


def now_nanos() -> int:
    """Current time in unix **nanoseconds**. Used by the audit log (D3 occurred_at)."""
    return time.time_ns()
