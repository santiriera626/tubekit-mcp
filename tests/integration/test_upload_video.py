from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import responses
from sqlalchemy import text

from tests.integration.conftest import tool_result

pytestmark = pytest.mark.integration


def _good_metadata() -> dict[str, object]:
    return {
        "title": "Demo Upload Video",
        "description": "Demo description for an upload.",
        "tags": ["demo", "test"],
        "ai_disclosure": True,
        "made_for_kids": False,
        "category_id": "10",
    }


@pytest.mark.asyncio
async def test_upload_video_happy_path(client, built, mocked_youtube, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    video = tmp_path / "track.mp4"
    video.write_bytes(b"FAKE-MP4-BYTES")
    mocked_youtube.add(
        responses.POST,
        "https://www.googleapis.com/upload/youtube/v3/videos",
        json={"id": "vid_123", "status": {"uploadStatus": "uploaded"}},
        status=200,
    )

    raw = await client.call_tool(
        "upload_video",
        {
            "channel": "alpha",
            "video_path": str(video),
            "metadata": _good_metadata(),
            "idempotency_key": "batch-2026-05-29-track-01",
        },
    )
    result = tool_result(raw)
    assert result["ok"] is True
    assert result["data"]["video_id"] == "vid_123"
    assert result["data"]["replay"] is False

    # video.uploaded audit row carries the file's sha256 (D3).
    expected_sha = hashlib.sha256(b"FAKE-MP4-BYTES").hexdigest()
    with built.ctx.deps.engine.connect() as conn:
        row = conn.execute(
            text("SELECT payload_json FROM audit_events WHERE event_type='video.uploaded'")
        ).fetchone()
    assert row is not None
    assert expected_sha in row[0]

    # Quota decremented by 1600 (D5).
    with built.ctx.deps.engine.connect() as conn:
        used = conn.execute(
            text("SELECT units_used FROM quota_buckets WHERE bucket_key='gcp-demo-project-prod#data'")
        ).scalar()
    assert used == 1600


@pytest.mark.asyncio
async def test_upload_video_empty_title_is_compliance_violation(  # type: ignore[no-untyped-def]
    client, mocked_youtube, tmp_path: Path
) -> None:
    video = tmp_path / "track.mp4"
    video.write_bytes(b"X")
    meta = _good_metadata()
    meta["title"] = "   "
    raw = await client.call_tool(
        "upload_video",
        {
            "channel": "alpha",
            "video_path": str(video),
            "metadata": meta,
            "idempotency_key": "k-empty-title",
        },
    )
    result = tool_result(raw)
    assert result["ok"] is False
    assert result["error"]["code"] == "compliance_violation"
    rule_ids = [v["rule_id"] for v in result["error"]["details"]["violations"]]
    assert "TITLE_EMPTY" in rule_ids


@pytest.mark.asyncio
async def test_upload_video_missing_disclosure_is_advisory_not_blocking(  # type: ignore[no-untyped-def]
    client, mocked_youtube, tmp_path: Path
) -> None:
    # AI_DISCLOSURE_MISSING is WARNING severity: the disclosure decision belongs
    # to the channel owner, so a false flag must not gate the upload.
    video = tmp_path / "track.mp4"
    video.write_bytes(b"X")
    mocked_youtube.add(
        responses.POST,
        "https://www.googleapis.com/upload/youtube/v3/videos",
        json={"id": "vid_no_disclosure", "status": {"uploadStatus": "uploaded"}},
        status=200,
    )
    meta = _good_metadata()
    meta["ai_disclosure"] = False
    raw = await client.call_tool(
        "upload_video",
        {
            "channel": "alpha",
            "video_path": str(video),
            "metadata": meta,
            "idempotency_key": "k-no-disclosure-advisory",
        },
    )
    result = tool_result(raw)
    assert result["ok"] is True
    assert result["data"]["video_id"] == "vid_no_disclosure"
