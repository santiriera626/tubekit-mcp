from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import uvicorn

from tubekit.config import Settings
from tubekit.transport import http_main


@pytest.fixture
def channels_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    channels = tmp_path / "channels.toml"
    channels.write_text(
        '[alpha]\nchannel_id = "UCalpha0000000"\ngcp_project_id = "p"\n'
        'quota_per_day = 10000\noauth_scopes = []\n',
        encoding="utf-8",
    )
    return str(channels)


def test_run_kwargs_defaults_preserve_uvicorn_behaviour() -> None:
    # Audit #10: the run knobs must default to uvicorn's own behaviour so adding
    # the config surface does not silently change the server. keepalive=5 is
    # uvicorn's default; limit_concurrency / graceful-shutdown default to None
    # (unbounded / no timeout), exactly as a bare uvicorn.run() would.
    kwargs = http_main._uvicorn_run_kwargs(Settings(), host="0.0.0.0", port=9000)
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 9000
    assert kwargs["timeout_keep_alive"] == 5
    assert kwargs["limit_concurrency"] is None
    assert kwargs["timeout_graceful_shutdown"] is None


def test_run_kwargs_reflect_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # The SSE/streamable-HTTP session-drop can now be tuned without
    # a code change: the three knobs come from env-backed Settings.
    monkeypatch.setenv("TUBEKIT_HTTP_KEEPALIVE_TIMEOUT", "120")
    monkeypatch.setenv("TUBEKIT_HTTP_LIMIT_CONCURRENCY", "64")
    monkeypatch.setenv("TUBEKIT_HTTP_GRACEFUL_SHUTDOWN_TIMEOUT", "30")
    kwargs = http_main._uvicorn_run_kwargs(Settings(), host="127.0.0.1", port=8080)
    assert kwargs["timeout_keep_alive"] == 120
    assert kwargs["limit_concurrency"] == 64
    assert kwargs["timeout_graceful_shutdown"] == 30


def test_run_kwargs_omit_proxy_headers_by_default() -> None:
    # Audit 2026-07-31 #5/#11: the proxy knobs must be ABSENT (not False/None)
    # when unset, so a deployment with no reverse proxy keeps uvicorn's own
    # defaults and nothing about the transport changes on upgrade.
    kwargs = http_main._uvicorn_run_kwargs(Settings(), host="127.0.0.1", port=8080)
    assert "forwarded_allow_ips" not in kwargs
    assert "proxy_headers" not in kwargs


def test_run_kwargs_enable_proxy_headers_when_trusted_cidr_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # With the trusted range set, uvicorn is told to honour Traefik's
    # X-Forwarded-*: that restores the caller's real IP into scope["client"]
    # (which seals every audit row, #5) and the https scheme (#11).
    monkeypatch.setenv("TUBEKIT_HTTP_FORWARDED_ALLOW_IPS", "172.18.0.0/16")
    kwargs = http_main._uvicorn_run_kwargs(Settings(), host="127.0.0.1", port=8080)
    assert kwargs["forwarded_allow_ips"] == "172.18.0.0/16"
    assert kwargs["proxy_headers"] is True


def test_wildcard_forwarded_allow_ips_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """`*` makes uvicorn return the LEFTMOST X-Forwarded-For entry, which is
    fully client-controlled — it would let anyone stamp audit rows with an IP of
    their choosing, i.e. the exact opposite of fixing #5. Refuse it at load."""
    monkeypatch.setenv("TUBEKIT_HTTP_FORWARDED_ALLOW_IPS", "*")
    with pytest.raises(ValueError, match=r"\*"):
        Settings()


def test_empty_forwarded_allow_ips_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    """compose.prod.yaml passes `${TUBEKIT_HTTP_FORWARDED_ALLOW_IPS:-}`, which
    substitutes an empty string when the operator has not set it. That must mean
    'unset', not 'enable proxy headers with an empty trusted set'."""
    monkeypatch.setenv("TUBEKIT_HTTP_FORWARDED_ALLOW_IPS", "")
    assert Settings().http_forwarded_allow_ips is None
    kwargs = http_main._uvicorn_run_kwargs(Settings(), host="127.0.0.1", port=8080)
    assert "proxy_headers" not in kwargs


def test_http_app_kwargs_empty_when_resumability_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Default: no event_store / retry_interval forwarded, so FastMCP.http_app
    # behaves byte-for-byte as before (opt-in only).
    monkeypatch.delenv("TUBEKIT_HTTP_SSE_RESUMABLE", raising=False)
    assert http_main._http_app_kwargs(Settings()) == {}


def test_http_app_kwargs_enables_event_store_and_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # When opted in, an in-memory EventStore enables MCP resumability (a dropped
    # SSE stream resumes via Last-Event-ID) and the retry hint is advertised.
    monkeypatch.setenv("TUBEKIT_HTTP_SSE_RESUMABLE", "true")
    monkeypatch.setenv("TUBEKIT_HTTP_SSE_RETRY_INTERVAL_MS", "3000")
    from fastmcp.server.event_store import EventStore

    kwargs = http_main._http_app_kwargs(Settings())
    assert isinstance(kwargs["event_store"], EventStore)
    assert kwargs["retry_interval"] == 3000


def test_build_http_app_forwards_resumability_kwargs(
    monkeypatch: pytest.MonkeyPatch, channels_path: str
) -> None:
    # build_http_app must splat the resumability kwargs into mcp.http_app, not
    # drop them — proves the wiring, mirroring the uvicorn forwarding test.
    monkeypatch.setenv("TUBEKIT_HTTP_SSE_RESUMABLE", "true")
    from tubekit.server import build_app

    built = build_app(actor_type="http_token", actor_id="x", channels_path=channels_path)
    captured: dict[str, Any] = {}

    def fake_http_app(**kwargs: Any) -> object:
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(built.mcp, "http_app", fake_http_app)
    http_main.build_http_app(built)
    assert "event_store" in captured
    assert captured["retry_interval"] == 2000  # default ms, opted in via the flag


def test_main_forwards_run_kwargs_to_uvicorn(
    monkeypatch: pytest.MonkeyPatch, channels_path: str
) -> None:
    # main() must pass the computed kwargs to uvicorn.run, not a bare
    # (app, host, port). Stub the actual serve loop and capture the call.
    monkeypatch.setenv("TUBEKIT_HTTP_KEEPALIVE_TIMEOUT", "75")
    captured: dict[str, Any] = {}

    def fake_run(app: Any, **kwargs: Any) -> None:
        captured["app"] = app
        captured["kwargs"] = kwargs

    monkeypatch.setattr(uvicorn, "run", fake_run)

    rc = http_main.main(
        ["--host", "127.0.0.1", "--port", "8081", "--channels", channels_path]
    )

    assert rc == 0
    assert captured["kwargs"]["host"] == "127.0.0.1"
    assert captured["kwargs"]["port"] == 8081
    assert captured["kwargs"]["timeout_keep_alive"] == 75
    assert "limit_concurrency" in captured["kwargs"]
    assert "timeout_graceful_shutdown" in captured["kwargs"]
