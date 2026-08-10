"""Upstream HTTP-error classification, incl. the 403 accessNotConfigured split.

A 403 can mean two very different things: the OAuth grant is bad
(``insufficientPermissions`` / refresh failure → ``oauth_channel_expired``), or
the GCP project has the API disabled (``accessNotConfigured`` /
``SERVICE_DISABLED`` → ``api_not_enabled``). Retrying the second is useless; the
operator must enable the API. This module tests the reason-aware split.
"""

from __future__ import annotations

import json
from typing import Any

from tubekit.upstream.errors import (
    ApiNotEnabled,
    NotFound,
    OAuthExpiredError,
    UpstreamError,
    classify_http_status,
    extract_help_url,
    extract_reason,
)


def _http_error(status: int, body: dict[str, Any] | bytes) -> Exception:
    from googleapiclient.errors import HttpError

    class _Resp:
        def __init__(self, s: int) -> None:
            self.status = s
            self.reason = "e"

    content = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    return HttpError(resp=_Resp(status), content=content)  # type: ignore[no-any-return]


_ACCESS_NOT_CONFIGURED: dict[str, Any] = {
    "error": {
        "code": 403,
        "message": (
            "YouTube Analytics API has not been used in project 111111111111 "
            "before or it is disabled."
        ),
        "errors": [
            {
                "message": "...",
                "domain": "usageLimits",
                "reason": "accessNotConfigured",
                "extendedHelp": (
                    "https://console.developers.google.com/apis/api/"
                    "youtubeanalytics.googleapis.com/overview?project=111111111111"
                ),
            }
        ],
        "status": "PERMISSION_DENIED",
    }
}

_SERVICE_DISABLED_ERRORINFO: dict[str, Any] = {
    "error": {
        "code": 403,
        "message": "YouTube Analytics API has not been used...",
        "status": "PERMISSION_DENIED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "SERVICE_DISABLED",
                "domain": "googleapis.com",
                "metadata": {"service": "youtubeanalytics.googleapis.com"},
            }
        ],
    }
}

_INSUFFICIENT_PERMISSIONS: dict[str, Any] = {
    "error": {
        "code": 403,
        "message": "Request had insufficient authentication scopes.",
        "errors": [{"reason": "insufficientPermissions", "domain": "global"}],
        "status": "PERMISSION_DENIED",
    }
}


def test_extract_reason_from_classic_errors_array() -> None:
    exc = _http_error(403, _ACCESS_NOT_CONFIGURED)
    assert extract_reason(exc) == "accessNotConfigured"


def test_extract_reason_from_error_info_details() -> None:
    exc = _http_error(403, _SERVICE_DISABLED_ERRORINFO)
    assert extract_reason(exc) == "SERVICE_DISABLED"


def test_extract_reason_none_for_empty_body() -> None:
    assert extract_reason(_http_error(403, b"{}")) is None
    assert extract_reason(_http_error(403, b"not json")) is None
    assert extract_reason(RuntimeError("no content attr")) is None


def test_extract_help_url() -> None:
    exc = _http_error(403, _ACCESS_NOT_CONFIGURED)
    url = extract_help_url(exc)
    assert url is not None and url.endswith("project=111111111111")
    assert extract_help_url(_http_error(403, _INSUFFICIENT_PERMISSIONS)) is None


def test_classify_403_access_not_configured_is_api_not_enabled() -> None:
    assert classify_http_status(403, "accessNotConfigured") is ApiNotEnabled
    assert classify_http_status(403, "SERVICE_DISABLED") is ApiNotEnabled


def test_classify_403_insufficient_permissions_is_oauth_expired() -> None:
    assert classify_http_status(403, "insufficientPermissions") is OAuthExpiredError


def test_classify_403_and_401_without_reason_are_oauth_expired() -> None:
    assert classify_http_status(403, None) is OAuthExpiredError
    assert classify_http_status(401, None) is OAuthExpiredError


def test_classify_other_statuses_unchanged() -> None:
    assert classify_http_status(404, "accessNotConfigured") is NotFound
    assert classify_http_status(500, None) is UpstreamError
    # accessNotConfigured only reroutes a 403, never another status
    assert classify_http_status(500, "accessNotConfigured") is UpstreamError
