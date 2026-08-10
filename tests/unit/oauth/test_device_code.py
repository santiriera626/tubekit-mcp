"""RFC 8628 device-authorization grant + scope normalization (ADR D12).

The real flow is exercised with an ``httpx.MockTransport`` so no network is
touched, and a no-op ``sleep`` so polling is instant.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tubekit.oauth.bootstrap import _default_run_device_code, normalize_scopes

CLIENT_CONFIG: dict[str, Any] = {
    "installed": {
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "shh",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
}

DEVICE_OK = {
    "device_code": "dev-123",
    "user_code": "ABCD-EFGH",
    "verification_url": "https://www.google.com/device",
    "interval": 5,
    "expires_in": 1800,
}


def _transport(
    device: dict[str, Any], token_steps: list[tuple[int, dict[str, Any]]]
) -> httpx.MockTransport:
    """Serve one device response then the queued token responses in order."""
    steps = iter(token_steps)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/device/code":
            return httpx.Response(200, json=device)
        if request.url.path == "/token":
            status, body = next(steps)
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": "not_found"})

    return httpx.MockTransport(handler)


def _noop(_seconds: float) -> None:
    return None


def test_device_code_happy_path_returns_refresh_token() -> None:
    transport = _transport(DEVICE_OK, [(200, {"refresh_token": "1//device-rt"})])
    rt, _granted = _default_run_device_code(
        CLIENT_CONFIG,
        ["https://www.googleapis.com/auth/youtube.upload"],
        transport=transport,
        sleep=_noop,
    )
    assert rt == "1//device-rt"


def test_device_code_missing_refresh_token_raises() -> None:
    transport = _transport(DEVICE_OK, [(200, {"access_token": "at-only"})])
    with pytest.raises(RuntimeError, match="refresh token"):
        _default_run_device_code(CLIENT_CONFIG, ["s"], transport=transport, sleep=_noop)


def test_device_code_slow_down_backs_off_then_succeeds() -> None:
    sleeps: list[float] = []
    transport = _transport(
        DEVICE_OK,
        [(400, {"error": "slow_down"}), (200, {"refresh_token": "1//rt"})],
    )
    rt, _granted = _default_run_device_code(
        CLIENT_CONFIG, ["s"], transport=transport, sleep=sleeps.append
    )
    assert rt == "1//rt"
    assert sleeps == [5, 10]


def test_device_code_polls_through_authorization_pending() -> None:
    transport = _transport(
        DEVICE_OK,
        [(400, {"error": "authorization_pending"}), (200, {"refresh_token": "1//rt"})],
    )
    rt, _granted = _default_run_device_code(CLIENT_CONFIG, ["s"], transport=transport, sleep=_noop)
    assert rt == "1//rt"


def test_device_code_access_denied_is_fatal() -> None:
    transport = _transport(DEVICE_OK, [(400, {"error": "access_denied"})])
    with pytest.raises(RuntimeError, match="access_denied"):
        _default_run_device_code(CLIENT_CONFIG, ["s"], transport=transport, sleep=_noop)


def test_device_code_requires_installed_or_web_client() -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(404))
    with pytest.raises(RuntimeError, match=r"installed.*web|web.*installed"):
        _default_run_device_code({"other": {}}, ["s"], transport=transport, sleep=_noop)


def test_normalize_scopes_passes_full_urls_through() -> None:
    url = "https://www.googleapis.com/auth/youtube.upload"
    assert normalize_scopes([url]) == [url]


def test_normalize_scopes_expands_known_shorthands() -> None:
    assert normalize_scopes(["youtube.upload", "youtube.readonly"]) == [
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    ]


def test_normalize_scopes_rejects_unknown_shorthand() -> None:
    with pytest.raises(ValueError, match="unknown"):
        normalize_scopes(["bogus.scope"])


def test_device_code_reports_the_scopes_google_actually_granted() -> None:
    """The token endpoint states what was consented to in `scope`; dropping it is
    what let a narrowed consent be persisted and attested as a full one (#4)."""
    transport = _transport(
        DEVICE_OK,
        [(200, {"refresh_token": "1//rt", "scope": "scope-a scope-b"})],
    )
    _rt, granted = _default_run_device_code(
        CLIENT_CONFIG, ["scope-a"], transport=transport, sleep=_noop
    )
    assert granted == ["scope-a", "scope-b"]


def test_device_code_reports_none_when_the_response_omits_scope() -> None:
    # None means "could not tell", not "nothing granted" — setup_channel then
    # falls back to the requested list rather than failing a valid bootstrap.
    transport = _transport(DEVICE_OK, [(200, {"refresh_token": "1//rt"})])
    _rt, granted = _default_run_device_code(
        CLIENT_CONFIG, ["s"], transport=transport, sleep=_noop
    )
    assert granted is None
