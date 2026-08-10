"""Integration test harness (ADR §1.3).

Builds the real composition root against a fresh migrated SQLite file and an
InMemoryTokenStore, then drives it through FastMCP's in-memory client (no
sockets).

Upstream YouTube is replaced by a network-free fake client injected into
`build_app(youtube=..., analytics=...)`. (Deviation from the plan's literal
`responses`-based harness, recorded in the plan-05 completion notes: the shipped
Plan 04 `YouTubeClient` drives the google-api-python-client over httplib2, which
`responses`/httpx-mock cannot intercept — a `responses` mock would let the call
escape to the real network and never match. The fake client preserves the exact
method contracts the services consume — `insert_video`, `get_video_status`,
`set_thumbnail`, `get_video_snippet`, `update_video`, `list_videos`,
`query` — and exposes a `responses`-shaped surface (`.add(...)`, `.calls`) so the
test bodies read unchanged. The real HTTP wire is already covered by Plan 04's
`tests/unit/upstream/test_youtube_client.py`.)
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastmcp import Client

from tubekit.config import Settings
from tubekit.server import BuiltApp, build_app
from tubekit.upstream.errors import UpstreamError


@dataclass
class _RecordedRequest:
    url: str


@dataclass
class _RecordedCall:
    request: _RecordedRequest


@dataclass
class _Registered:
    method: str
    url: str
    json: dict[str, Any]
    status: int


class FakeYouTube:
    """Network-free stand-in for `YouTubeClient` with a responses-shaped API.

    `add(method, url, json=..., status=...)` registers a canned response keyed by
    URL; `calls` records each upstream method invocation as a `.request.url`
    entry so tests can assert call counts (e.g. "insert called exactly once").
    """

    _UPLOAD_MARK = "upload/youtube/v3/videos"

    def __init__(self) -> None:
        self._registered: list[_Registered] = []
        self.calls: list[_RecordedCall] = []

    # --- responses-shaped registration surface --------------------------------
    def add(
        self, method: Any, url: str, *, json: dict[str, Any] | None = None, status: int = 200
    ) -> None:
        self._registered.append(
            _Registered(method=str(method), url=url, json=json or {}, status=status)
        )

    def _match(self, mark: str) -> _Registered | None:
        for reg in self._registered:
            if mark in reg.url:
                return reg
        return None

    # --- YouTubeClient method contract (Plan 04 Seam 9) -----------------------
    def insert_video(
        self, *, snippet: dict[str, Any], status: dict[str, Any], media_path: str,
        notify_subscribers: bool = False,
    ) -> str:
        self.calls.append(
            _RecordedCall(
                _RecordedRequest("https://www.googleapis.com/upload/youtube/v3/videos")
            )
        )
        reg = self._match(self._UPLOAD_MARK)
        if reg is None or reg.status >= 400:
            raise UpstreamError(
                operation="youtube.videos.insert",
                http_status=reg.status if reg else 500,
                message="mocked upstream failure",
            )
        return str(reg.json["id"])

    def get_video_status(self, *, video_id: str) -> dict[str, Any]:
        self.calls.append(
            _RecordedCall(_RecordedRequest("https://www.googleapis.com/youtube/v3/videos"))
        )
        reg = self._match("youtube/v3/videos")
        return dict((reg.json if reg else {}).get("status", {}))

    def get_video_snippet(self, *, video_id: str) -> dict[str, Any]:
        reg = self._match("youtube/v3/videos")
        return dict(reg.json) if reg else {"snippet": {}}

    def update_video(
        self, *, video_id: str, snippet: dict[str, Any], status: dict[str, Any]
    ) -> dict[str, Any]:
        self.calls.append(
            _RecordedCall(_RecordedRequest("https://www.googleapis.com/youtube/v3/videos"))
        )
        reg = self._match("youtube/v3/videos")
        return dict(reg.json) if reg else {"id": video_id}

    def set_thumbnail(self, *, video_id: str, thumbnail_path: str) -> None:
        self.calls.append(
            _RecordedCall(_RecordedRequest("https://www.googleapis.com/upload/youtube/v3/thumbnails"))
        )

    def list_videos(self, *, page_size: int, page_token: str | None) -> dict[str, Any]:
        reg = self._match("youtube/v3/")
        return dict(reg.json) if reg else {"items": [], "nextPageToken": None}


class FakeAnalytics:
    """Network-free stand-in for `AnalyticsClient`."""

    def __init__(self) -> None:
        self.calls: list[_RecordedCall] = []
        self._result: dict[str, Any] = {"columns": [], "rows": []}

    def set_result(self, result: dict[str, Any]) -> None:
        self._result = result

    def query(
        self,
        *,
        channel_id: str,
        metrics: list[str],
        dimensions: list[str],
        start_date: str,
        end_date: str,
    ) -> dict[str, Any]:
        self.calls.append(
            _RecordedCall(_RecordedRequest("https://youtubeanalytics.googleapis.com/v2/reports"))
        )
        return self._result


class _AliveCredentials:
    """Network-free stand-in for refreshed Google credentials (Seam 11).

    Returned by the injected ``credentials_for`` so the upload path's
    ``oauth_preflight(live_probe=True)`` treats the seeded grant as
    live without a real google-auth refresh. ``oauth_preflight`` ignores the
    returned value; ``check_oauth`` reads ``.expiry`` (None → unknown), so a bare
    attribute holder suffices."""

    token: str | None = "ya29.stub-access-token"
    expiry: Any = None


@dataclass
class _Harness:
    youtube: FakeYouTube = field(default_factory=FakeYouTube)
    analytics: FakeAnalytics = field(default_factory=FakeAnalytics)


@pytest.fixture
def channels_file(tmp_path: Path) -> str:
    path = tmp_path / "channels.toml"
    path.write_text(
        """
[alpha]
channel_id = "UCalpha0000000"
gcp_project_id = "demo-project-prod"
quota_per_day = 10000
oauth_scopes = ["https://www.googleapis.com/auth/youtube.upload"]

[beta]
channel_id = "UCbeta0000000"
gcp_project_id = "demo-project-beta"
quota_per_day = 10000
oauth_scopes = ["https://www.googleapis.com/auth/youtube.upload"]
""",
        encoding="utf-8",
    )
    return str(path)


@pytest.fixture
def settings(
    migrate_db: Callable[[str | Path], None], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Settings:
    db = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db))
    monkeypatch.setenv("TUBEKIT_TOKEN_BACKEND", "in_memory")
    monkeypatch.delenv("TUBEKIT_OTLP_ENDPOINT", raising=False)
    migrate_db(db)
    return Settings()


@pytest.fixture
def _harness() -> _Harness:
    return _Harness()


@pytest.fixture
def built(settings: Settings, channels_file: str, _harness: _Harness) -> BuiltApp:
    app = build_app(
        settings,
        actor_type="stdio",
        actor_id="local",
        channels_path=channels_file,
        youtube=_harness.youtube,
        analytics=_harness.analytics,
        # Network-free OAuth liveness: the real provider would refresh the fake
        # refresh token against Google and raise ChannelOAuthExpired, which red-
        # lined the upload-path tests. The probe ignores the value.
        credentials_for=lambda _alias: _AliveCredentials(),
    )
    # Seed an in-memory refresh token for both channels so OAuth refresh succeeds.
    # TokenStore.put is the canonical write surface (Plan 00 Seam 10); there is
    # no put_refresh_token method.
    for alias, cid in (("alpha", "UCalpha0000000"), ("beta", "UCbeta0000000")):
        app.ctx.deps.token_store.put(
            channel_alias=alias,
            channel_id=cid,
            gcp_project_id="demo-project-prod",
            refresh_token="1//fake-refresh",
            scopes=["https://www.googleapis.com/auth/youtube"],
        )
    return app


@pytest_asyncio.fixture
async def client(built: BuiltApp) -> AsyncIterator[Client[Any]]:
    async with Client(built.mcp) as c:
        yield c


@pytest.fixture
def mocked_youtube(built: BuiltApp, _harness: _Harness) -> FakeYouTube:
    """The injected fake YouTube client (responses-shaped: `.add`, `.calls`)."""
    return _harness.youtube


def tool_result(raw: Any) -> dict[str, Any]:
    """Unwrap a FastMCP CallToolResult into the plain ToolResult dict.

    FastMCP wraps a discriminated-union return value under a single ``result``
    key in ``structured_content``; the text content block carries the unwrapped
    envelope. Prefer the structured form (unwrapping ``result``) and fall back to
    the text block.
    """
    structured = getattr(raw, "structured_content", None)
    if isinstance(structured, dict):
        if set(structured.keys()) == {"result"} and isinstance(structured["result"], dict):
            return dict(structured["result"])
        if "ok" in structured:
            return dict(structured)
    block = raw.content[0]
    return dict(json.loads(block.text))
