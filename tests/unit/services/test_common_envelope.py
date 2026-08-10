"""Unit tests for the shared success-envelope helper (services/_common.py).

The quota soft-warning passthrough (Seam 12) used to be copy-pasted at the tail
of ten services. Audit finding #14 recorded that exact shape of duplication as
the root cause that let a precondition invariant drift across services, so the
helper lives in `_common` with the other shared preconditions and gets its own
tests here.
"""

from __future__ import annotations

from typing import Any

import pytest

from tubekit.models.envelope import ToolResultSuccess
from tubekit.ratelimit.ledger import DecrementOutcome
from tubekit.services._common import require_page_size, success_with_quota
from tubekit.services.errors import ValidationError


def _outcome(warning: dict[str, Any] | None) -> DecrementOutcome:
    return DecrementOutcome(allowed=True, units_remaining=42, quota_warning=warning)


def test_success_without_warning_leaves_data_untouched() -> None:
    result = success_with_quota({"items": []}, _outcome(None))

    assert isinstance(result, ToolResultSuccess)
    assert result.data == {"items": []}
    assert "_quota_warning" not in result.data


def test_success_with_warning_lifts_it_onto_the_data_block() -> None:
    warning = {"remaining": 120, "threshold": 0.9}

    result = success_with_quota({"items": []}, _outcome(warning))

    # The tool layer (tools/_context.run_tool) pops `_quota_warning` off `data`
    # and moves it into the envelope's own field, so the key must be exactly
    # this one — a rename here silently drops the warning at the seam.
    assert result.data["_quota_warning"] == warning


def test_success_with_warning_mutates_the_callers_dict_in_place() -> None:
    """Services build `data` and hand it over; the warning lands on their dict too.

    The envelope's payload is a Pydantic-validated *copy*, not the same object,
    so this asserts equality of contents rather than identity.
    """
    warning = {"remaining": 5}
    data: dict[str, object] = {"video_id": "abc"}

    result = success_with_quota(data, _outcome(warning))

    assert data["_quota_warning"] == warning
    assert result.data == data


def test_explicit_warning_overrides_the_outcome_warning() -> None:
    """Portfolio reports charge once per channel and report the most urgent one."""
    most_urgent = {"remaining": 1}

    result = success_with_quota({}, _outcome({"remaining": 999}), warning=most_urgent)

    assert result.data["_quota_warning"] == most_urgent


def test_explicit_none_warning_with_no_outcome_adds_no_key() -> None:
    result = success_with_quota({}, None, warning=None)

    assert result.data == {}


def test_require_page_size_accepts_the_inclusive_bounds() -> None:
    require_page_size(1)
    require_page_size(50)


def test_require_page_size_rejects_zero_and_over_maximum() -> None:
    for bad in (0, -1, 51):
        with pytest.raises(ValidationError) as excinfo:
            require_page_size(bad)
        # Message and details are the envelope `list_comments` already ships;
        # changing them here would change that tool's public error payload.
        assert excinfo.value.message == "page_size must be between 1 and 50"
        assert excinfo.value.details == {"field": "page_size", "value": bad}


def test_require_page_size_maximum_is_overridable() -> None:
    require_page_size(100, maximum=100)
    with pytest.raises(ValidationError) as excinfo:
        require_page_size(101, maximum=100)
    assert excinfo.value.message == "page_size must be between 1 and 100"
