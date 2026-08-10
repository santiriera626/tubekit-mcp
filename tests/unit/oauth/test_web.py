"""Headless web auth-code flow with manual code paste (ADR D12).

This is the only bootstrap flow that surfaces Google's Brand Account chooser,
so it is the one that can bootstrap a YouTube brand channel on a headless host.
The token exchange is exercised with an ``httpx.MockTransport`` so no network is
touched, and the consent step is driven by a fake ``prompt`` so nothing blocks
on stdin.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

import httpx
import pytest

from tubekit.oauth.bootstrap import _default_run_web

CLIENT_CONFIG: dict[str, Any] = {
    "installed": {
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "shh",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
}


def _token_transport(
    status: int, body: dict[str, Any], *, capture: dict[str, Any] | None = None
) -> httpx.MockTransport:
    """Serve the token endpoint once, capturing the posted form for assertions."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            if capture is not None:
                capture["form"] = dict(
                    urllib.parse.parse_qsl(request.content.decode())
                )
            return httpx.Response(status, json=body)
        return httpx.Response(404, json={"error": "not_found"})

    return httpx.MockTransport(handler)


def test_web_happy_path_returns_refresh_token() -> None:
    capture: dict[str, Any] = {}
    transport = _token_transport(200, {"refresh_token": "1//web-rt"}, capture=capture)
    rt, _granted = _default_run_web(
        CLIENT_CONFIG,
        ["https://www.googleapis.com/auth/youtube.upload"],
        prompt=lambda _msg: "4/auth-code",
        transport=transport,
    )
    assert rt == "1//web-rt"
    # The pasted code is exchanged with grant_type=authorization_code:
    assert capture["form"]["code"] == "4/auth-code"
    assert capture["form"]["grant_type"] == "authorization_code"


def test_web_extracts_code_from_pasted_redirect_url() -> None:
    capture: dict[str, Any] = {}
    transport = _token_transport(200, {"refresh_token": "1//web-rt"}, capture=capture)
    pasted = "http://localhost/?code=4/redirect-code&scope=https://x&authuser=0"
    rt, _granted = _default_run_web(
        CLIENT_CONFIG, ["s"], prompt=lambda _msg: pasted, transport=transport
    )
    assert rt == "1//web-rt"
    assert capture["form"]["code"] == "4/redirect-code"


def test_web_code_in_fragment_raises_clean_error() -> None:
    # The browser often copies the fragment too: "code=" is present but not as a
    # query parameter. This must surface a clean RuntimeError, not a KeyError.
    transport = httpx.MockTransport(lambda _r: httpx.Response(404))
    with pytest.raises(RuntimeError, match="bare authorization code"):
        _default_run_web(
            CLIENT_CONFIG,
            ["s"],
            prompt=lambda _msg: "http://localhost/#code=4/abc",
            transport=transport,
        )


def test_web_missing_refresh_token_raises() -> None:
    transport = _token_transport(200, {"access_token": "at-only"})
    with pytest.raises(RuntimeError, match="refresh token"):
        _default_run_web(
            CLIENT_CONFIG, ["s"], prompt=lambda _msg: "code", transport=transport
        )


def test_web_token_error_is_fatal() -> None:
    transport = _token_transport(400, {"error": "invalid_grant"})
    with pytest.raises(httpx.HTTPStatusError):
        _default_run_web(
            CLIENT_CONFIG, ["s"], prompt=lambda _msg: "code", transport=transport
        )


def test_web_requires_installed_or_web_client() -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(404))
    with pytest.raises(RuntimeError, match=r"installed.*web|web.*installed"):
        _default_run_web(
            {"other": {}}, ["s"], prompt=lambda _msg: "code", transport=transport
        )


def test_web_reports_the_scopes_google_actually_granted() -> None:
    """Same as the device-code flow: the token response says what was consented
    to, and it is that list — not the requested one — that gets stored and sealed
    into the audit chain (#4)."""
    transport = _token_transport(
        200, {"refresh_token": "1//web-rt", "scope": "scope-a scope-b"}
    )
    _rt, granted = _default_run_web(
        CLIENT_CONFIG, ["scope-a"], prompt=lambda _msg: "4/code", transport=transport
    )
    assert granted == ["scope-a", "scope-b"]


def test_web_reports_none_when_the_response_omits_scope() -> None:
    transport = _token_transport(200, {"refresh_token": "1//web-rt"})
    _rt, granted = _default_run_web(
        CLIENT_CONFIG, ["s"], prompt=lambda _msg: "4/code", transport=transport
    )
    assert granted is None
