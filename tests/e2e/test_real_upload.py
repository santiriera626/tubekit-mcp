"""Real private upload against a real channel (ADR §4 safety invariants)."""

from __future__ import annotations

import json
import uuid

import pytest
import pytest_asyncio
from fastmcp import Client

from tubekit.config import Settings
from tubekit.server import build_app

pytestmark = pytest.mark.e2e


@pytest_asyncio.fixture
async def client():  # type: ignore[no-untyped-def]
    built = build_app(Settings(), actor_type="stdio", actor_id="e2e")
    async with Client(built.mcp) as c:
        yield c


@pytest.mark.asyncio
async def test_real_private_upload(client, e2e_channel: str, e2e_video: str) -> None:  # type: ignore[no-untyped-def]
    raw = await client.call_tool(
        "upload_video",
        {
            "channel": e2e_channel,
            "video_path": e2e_video,
            "metadata": {
                "title": f"tubekit-e2e {uuid.uuid4().hex[:8]}",
                "description": "Automated tubekit e2e test upload. Safe to delete.",
                "tags": ["tubekit-e2e"],
                "ai_disclosure": True,
                "made_for_kids": False,
                "category_id": "22",
            },
            "idempotency_key": f"e2e-{uuid.uuid4().hex}",
            "privacy_status": "private",
            "notify_subscribers": False,
        },
    )
    structured = getattr(raw, "structured_content", None)
    result = structured if structured is not None else json.loads(raw.content[0].text)
    assert result["ok"] is True
    assert result["data"]["video_id"]
