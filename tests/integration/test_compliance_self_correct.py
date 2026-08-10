from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import responses

from tests.integration.conftest import tool_result

pytestmark = pytest.mark.integration


def _apply_suggestion(metadata: dict[str, Any], suggestion: dict[str, Any]) -> dict[str, Any]:
    """Minimal LLM-client emulation: apply a single Suggestion to the metadata."""
    field = suggestion["field"].removeprefix("metadata.")
    if suggestion["action"] == "set":
        metadata[field] = suggestion["value"]
    elif suggestion["action"] == "truncate":
        metadata[field] = metadata[field][: int(suggestion["value"])]
    elif suggestion["action"] == "remove":
        metadata.pop(field, None)
    return metadata


@pytest.mark.asyncio
async def test_compliance_self_correction_loop(client, mocked_youtube, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    video = tmp_path / "loop.mp4"
    video.write_bytes(b"SELF-CORRECT-BYTES")
    mocked_youtube.add(
        responses.POST,
        "https://www.googleapis.com/upload/youtube/v3/videos",
        json={"id": "vid_corrected", "status": {"uploadStatus": "uploaded"}},
        status=200,
    )

    # 1) Submit metadata with a title over the 100-character limit.
    metadata: dict[str, Any] = {
        "title": "Dreamscape " * 11,  # 121 chars -> TITLE_TOO_LONG (ERROR)
        "description": "An AI-generated demo piece.",
        "tags": ["demo"],
        "ai_disclosure": True,
        "made_for_kids": False,
        "category_id": "10",
    }
    first = tool_result(
        await client.call_tool(
            "upload_video",
            {
                "channel": "alpha",
                "video_path": str(video),
                "metadata": metadata,
                "idempotency_key": "self-correct-1",
            },
        )
    )

    # 2) Receive compliance_violation with an actionable Suggestion.
    assert first["ok"] is False
    assert first["error"]["code"] == "compliance_violation"
    violation = next(
        v for v in first["error"]["details"]["violations"] if v["rule_id"] == "TITLE_TOO_LONG"
    )
    suggestion = violation["suggestion"]
    assert suggestion == {
        "action": "truncate",
        "field": "metadata.title",
        "value": 100,
        "pattern": None,
        "replacement": None,
    }

    # 3) Apply the suggestion and re-call with a fresh idempotency key.
    metadata = _apply_suggestion(metadata, suggestion)
    second = tool_result(
        await client.call_tool(
            "upload_video",
            {
                "channel": "alpha",
                "video_path": str(video),
                "metadata": metadata,
                "idempotency_key": "self-correct-2",
            },
        )
    )

    # 4) Success.
    assert second["ok"] is True
    assert second["data"]["video_id"] == "vid_corrected"
