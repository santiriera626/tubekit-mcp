"""Upstream (Google API) error taxonomy (Plan 00 Seam 11) mapped to ADR D8.

Services translate these into the tool envelope's ErrorCode:
  - ApiNotEnabled     -> api_not_enabled (403 accessNotConfigured / SERVICE_DISABLED)
  - OAuthExpiredError -> oauth_channel_expired (401/403; subclass of UpstreamError)
  - NotFound          -> not_found
  - UpstreamError     -> upstream_error

Canonical attribute name is ``http_status`` (NOT ``status``); the 404 class is
named ``NotFound`` (NOT ``UpstreamNotFoundError``).

A 403 is ambiguous: it is either a dead/insufficient OAuth grant
(``insufficientPermissions`` / refresh failure) or the GCP project having the
API *disabled* (``accessNotConfigured`` / ``SERVICE_DISABLED``). Only the first
is fixed by re-consenting; the second needs the operator to enable the API. The
reason code lives in the ``HttpError`` body and is extracted here so the two do
not collapse into one misleading ``oauth_channel_expired``.
"""

from __future__ import annotations

import json
from typing import Any, NoReturn


class UpstreamError(Exception):
    """A non-retryable-or-exhausted upstream failure (ADR D8 upstream_error)."""

    def __init__(self, *, operation: str, http_status: int, message: str) -> None:
        self.operation = operation
        self.http_status = http_status  # canonical attribute name (NOT `status`)
        self.message = message
        super().__init__(f"{operation} failed with HTTP {http_status}: {message}")


class OAuthExpiredError(UpstreamError):
    """401/403 — the channel's OAuth grant is invalid/expired (oauth_channel_expired)."""


class ApiNotEnabled(UpstreamError):
    """403 accessNotConfigured/SERVICE_DISABLED — the Google API is disabled in the
    GCP project (api_not_enabled). Not an OAuth problem and not retryable: the
    operator must enable the API in the Cloud console. Carries the ``reason`` code
    and, when the body provides it, the ``help_url`` console deep-link."""

    def __init__(
        self,
        *,
        operation: str,
        http_status: int,
        message: str,
        reason: str | None = None,
        help_url: str | None = None,
    ) -> None:
        super().__init__(operation=operation, http_status=http_status, message=message)
        self.reason = reason
        self.help_url = help_url


class NotFound(UpstreamError):
    """404 — the referenced resource does not exist (not_found). Canonical name."""

    def __init__(self, *, operation: str = "", message: str = "", resource: str = "") -> None:
        super().__init__(
            operation=operation or "upstream",
            http_status=404,
            message=message or f"not found: {resource}",
        )
        self.resource = resource


# Reason codes (compared case-insensitively) that mean "the GCP project has this
# API disabled", not "the OAuth grant is bad": the classic Data-API ``reason``
# and the newer google.rpc.ErrorInfo ``reason``.
_API_DISABLED_REASONS = frozenset({"accessnotconfigured", "servicedisabled"})


def _error_body(exc: object) -> dict[str, Any] | None:
    """Best-effort parse of a googleapiclient ``HttpError`` JSON body's ``error``.

    Duck-typed: never imports googleapiclient, just reads the ``content``
    attribute (bytes or str). Returns the inner ``error`` object or ``None``.
    """
    content = getattr(exc, "content", None)
    if content is None:
        return None
    if isinstance(content, (bytes, bytearray)):
        try:
            content = content.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(content, str):
        return None
    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        return None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict):
            return error
    return None


def extract_reason(exc: object) -> str | None:
    """The Google API ``reason`` code from an ``HttpError`` body, or ``None``.

    Checks the classic ``error.errors[].reason`` first, then the newer
    ``error.details[].reason`` (google.rpc.ErrorInfo). Returned verbatim (callers
    compare case-insensitively).
    """
    err = _error_body(exc)
    if err is None:
        return None
    for entry in err.get("errors") or []:
        if isinstance(entry, dict) and entry.get("reason"):
            return str(entry["reason"])
    for detail in err.get("details") or []:
        if isinstance(detail, dict) and detail.get("reason"):
            return str(detail["reason"])
    return None


def extract_help_url(exc: object) -> str | None:
    """The ``extendedHelp`` console deep-link Google embeds in a disabled-API body."""
    err = _error_body(exc)
    if err is None:
        return None
    for entry in err.get("errors") or []:
        if isinstance(entry, dict) and entry.get("extendedHelp"):
            return str(entry["extendedHelp"])
    return None


def classify_http_status(status: int, reason: str | None = None) -> type[UpstreamError]:
    """Map an HTTP status (+ optional Google ``reason``) to the class to raise."""
    # Normalise away case and underscores so both the classic Data-API
    # ``accessNotConfigured`` and the ErrorInfo ``SERVICE_DISABLED`` match.
    normalized = reason.lower().replace("_", "") if reason is not None else None
    if status == 403 and normalized in _API_DISABLED_REASONS:
        return ApiNotEnabled
    if status in (401, 403):
        return OAuthExpiredError
    if status == 404:
        return NotFound
    return UpstreamError


def raise_for_http_status(
    *, status: int, operation: str, message: str, exc: object = None
) -> NoReturn:
    """Construct and raise the right upstream exception for ``status``.

    The single classification point for both API clients. ``exc`` (the original
    ``HttpError``) is inspected for the Google ``reason`` so a disabled-API 403
    becomes :class:`ApiNotEnabled` rather than :class:`OAuthExpiredError`.
    ``NotFound``/``ApiNotEnabled`` have distinct constructors, so are built
    separately; everything else takes ``http_status``.
    """
    reason = extract_reason(exc) if exc is not None else None
    cls = classify_http_status(status, reason)
    if cls is NotFound:
        raise NotFound(operation=operation, message=message)
    if cls is ApiNotEnabled:
        raise ApiNotEnabled(
            operation=operation,
            http_status=status,
            message=message,
            reason=reason,
            help_url=extract_help_url(exc),
        )
    raise cls(operation=operation, http_status=status, message=message)


def is_retryable_status(status: int) -> bool:
    """Transient statuses worth exactly one retry (ADR D9 single retry)."""
    return status in (429, 500, 502, 503, 504)
