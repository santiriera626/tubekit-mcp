"""Privacy-preserving attribute filter (ADR D9)."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"
_DANGEROUS = re.compile(r"(?i)(token|secret|key|password|authorization)")
_ALLOW_SUFFIXES = (".id", ".fp", "_fp")


def redact(attrs: dict[str, Any] | None) -> dict[str, Any]:
    """Return a copy of ``attrs`` with sensitive values replaced.

    A key matching ``_DANGEROUS`` (case-insensitive) is redacted, UNLESS the
    key explicitly identifies a fingerprint/identifier (suffixed with ``.id``,
    ``.fp``, or ``_fp``) — those are safe to export.
    """
    if not isinstance(attrs, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in attrs.items():
        if _DANGEROUS.search(k) and not k.endswith(_ALLOW_SUFFIXES):
            out[k] = REDACTED
        else:
            out[k] = v
    return out
