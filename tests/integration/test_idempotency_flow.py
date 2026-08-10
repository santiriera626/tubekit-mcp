from __future__ import annotations

from pathlib import Path

import pytest
import responses

from tests.integration.conftest import tool_result

pytestmark = pytest.mark.integration


def _meta() -> dict[str, object]:
    return {
        "title": "Loop A",
        "description": "d",
        "tags": [],
        "ai_disclosure": True,
        "made_for_kids": False,
        "category_id": "10",
    }


@pytest.mark.asyncio
async def test_replay_same_key_same_video_returns_cached(  # type: ignore[no-untyped-def]
    client, mocked_youtube, tmp_path: Path
) -> None:
    video = tmp_path / "a.mp4"
    video.write_bytes(b"SAME-BYTES")
    mocked_youtube.add(
        responses.POST,
        "https://www.googleapis.com/upload/youtube/v3/videos",
        json={"id": "vid_once", "status": {"uploadStatus": "uploaded"}},
        status=200,
    )
    args = {
        "channel": "alpha",
        "video_path": str(video),
        "metadata": _meta(),
        "idempotency_key": "same-key",
    }

    first = tool_result(await client.call_tool("upload_video", args))
    second = tool_result(await client.call_tool("upload_video", args))

    assert first["ok"] is True and first["data"]["replay"] is False
    assert second["ok"] is True and second["data"]["replay"] is True
    assert second["data"]["video_id"] == "vid_once"
    # YouTube insert called exactly once.
    inserts = [c for c in mocked_youtube.calls if "upload/youtube/v3/videos" in c.request.url]
    assert len(inserts) == 1


@pytest.mark.asyncio
async def test_same_key_different_video_is_conflict(  # type: ignore[no-untyped-def]
    client, mocked_youtube, tmp_path: Path
) -> None:
    v1 = tmp_path / "v1.mp4"
    v1.write_bytes(b"BYTES-ONE")
    v2 = tmp_path / "v2.mp4"
    v2.write_bytes(b"BYTES-TWO")
    mocked_youtube.add(
        responses.POST,
        "https://www.googleapis.com/upload/youtube/v3/videos",
        json={"id": "vid_a", "status": {"uploadStatus": "uploaded"}},
        status=200,
    )
    base = {"channel": "alpha", "metadata": _meta(), "idempotency_key": "dup-key-01"}
    tool_result(await client.call_tool("upload_video", {**base, "video_path": str(v1)}))
    conflict = tool_result(await client.call_tool("upload_video", {**base, "video_path": str(v2)}))

    assert conflict["ok"] is False
    assert conflict["error"]["code"] == "idempotency_conflict"
    details = conflict["error"]["details"]
    assert details["stored_video_sha256"] != details["submitted_video_sha256"]
