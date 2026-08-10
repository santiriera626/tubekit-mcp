"""Tool-layer re-export of the domain-error mapper (ADR D8 dividing line).

The actual mapper and marker classes live in `tubekit.services.errors` (Plan 04),
which is FastMCP-free so the `services/` layer can call it without violating D10.
This module re-exports them so Plan 05's `run_tool` and the unit tests keep the
`from tubekit.tools._envelope import ComplianceFailed, ValidationError, to_failure`
import path. `to_failure` is `tubekit.services.errors.to_tool_error`.

- `ValidationError` — tool/service input validation (e.g. page_size bounds)
  that Pydantic did not already reject.
- `ComplianceFailed` — wraps a failing `ComplianceReport` so the LLM receives the
  full violations + suggestions list (the self-correction payload).
"""

from __future__ import annotations

from tubekit.services.errors import (
    ComplianceFailed,
    ValidationError,
)
from tubekit.services.errors import (
    to_tool_error as to_failure,
)

__all__ = ["ComplianceFailed", "ValidationError", "to_failure"]
