from __future__ import annotations

from pathlib import Path

import pytest
import responses
from sqlalchemy import text

from tests.integration.conftest import tool_result
from tubekit import clock
from tubekit.ratelimit.buckets import la_date_for_unix

pytestmark = pytest.mark.integration


def _meta() -> dict[str, object]:
    return {
        "title": "Loop",
        "description": "d",
        "tags": [],
        "ai_disclosure": True,
        "made_for_kids": False,
        "category_id": "10",
    }


@pytest.mark.asyncio
async def test_quota_exhaustion_hard_fails_and_audits(  # type: ignore[no-untyped-def]
    client, built, mocked_youtube, tmp_path: Path
) -> None:
    # Pre-set the bucket near exhaustion: 320 units remaining, an upload needs 1600.
    # ``last_reset_at_la_date`` must equal *today's* America/Los_Angeles date so the
    # lazy midnight reset does not zero ``units_used`` before the decrement runs.
    today_la = la_date_for_unix(clock.now_unix())
    with built.ctx.deps.engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO quota_buckets (bucket_key, quota_per_day, units_used, last_reset_at_la_date)
                VALUES ('gcp-demo-project-prod#data', 10000, 9680, :today)
                ON CONFLICT(bucket_key) DO UPDATE SET units_used=9680, last_reset_at_la_date=:today
                """
            ),
            {"today": today_la},
        )
    mocked_youtube.add(
        responses.POST,
        "https://www.googleapis.com/upload/youtube/v3/videos",
        json={"id": "should_not_be_called"},
        status=200,
    )
    video = tmp_path / "v.mp4"
    video.write_bytes(b"BYTES")

    result = tool_result(
        await client.call_tool(
            "upload_video",
            {
                "channel": "alpha",
                "video_path": str(video),
                "metadata": _meta(),
                "idempotency_key": "q-key-001",
            },
        )
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "quota_exceeded"
    details = result["error"]["details"]
    assert details["units_required"] == 1600
    assert details["units_remaining"] == 320
    assert "retry_after_seconds" in details

    # YouTube was never called (hard fail before upstream).
    inserts = [c for c in mocked_youtube.calls if "upload/youtube/v3/videos" in c.request.url]
    assert len(inserts) == 0

    # rate_limit.quota_exceeded audit row exists (D5).
    with built.ctx.deps.engine.connect() as conn:
        row = conn.execute(
            text("SELECT payload_json FROM audit_events WHERE event_type='rate_limit.quota_exceeded'")
        ).fetchone()
    assert row is not None
    assert "gcp-demo-project-prod#data" in row[0]


@pytest.mark.asyncio
async def test_quota_exhaustion_writes_exactly_one_audit_row_with_the_real_actor(  # type: ignore[no-untyped-def]
    client, built, mocked_youtube, tmp_path: Path
) -> None:
    """One throttle, one row — attributed to whoever actually made the call.

    `upload_video` used to append its own `rate_limit.quota_exceeded` on top of
    the one the ledger already writes, so the single most audit-worthy tool was
    the one that double-counted. The two rows also disagreed on payload shape
    and on attribution, which is worse than either alone: reading the chain, one
    throttle looked like two events whose actor depended on which row you hit.
    """
    today_la = la_date_for_unix(clock.now_unix())
    with built.ctx.deps.engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO quota_buckets (bucket_key, quota_per_day, units_used, last_reset_at_la_date)
                VALUES ('gcp-demo-project-prod#data', 10000, 9680, :today)
                ON CONFLICT(bucket_key) DO UPDATE SET units_used=9680, last_reset_at_la_date=:today
                """
            ),
            {"today": today_la},
        )
    video = tmp_path / "v.mp4"
    video.write_bytes(b"BYTES")

    result = tool_result(
        await client.call_tool(
            "upload_video",
            {
                "channel": "alpha",
                "video_path": str(video),
                "metadata": _meta(),
                "idempotency_key": "q-key-002",
            },
        )
    )
    assert result["ok"] is False
    assert result["error"]["code"] == "quota_exceeded"

    with built.ctx.deps.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT actor_type, actor_id, channel_id, payload_json FROM audit_events "
                "WHERE event_type='rate_limit.quota_exceeded'"
            )
        ).fetchall()

    assert len(rows) == 1, f"expected one throttle row, got {len(rows)}"
    actor_type, actor_id, channel_id, payload = rows[0]
    assert (actor_type, actor_id) == built.ctx.deps.actor
    assert channel_id  # the throttled channel must be identifiable in the chain
    assert "gcp-demo-project-prod#data" in payload
