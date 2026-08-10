"""Comments service: digest/list/thread/mark through canonical preconditions
(spec 2026-07-14 §4, §8-§10)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from tubekit.models.cfg import ChannelConfig
from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services import comments as comments_service
from tubekit.upstream.errors import UpstreamError


def _thread_item(cid: str, video: str = "vidA") -> dict[str, Any]:
    return {
        "id": cid,
        "snippet": {
            "videoId": video,
            "totalReplyCount": 0,
            "topLevelComment": {
                "id": cid,
                "snippet": {
                    "authorDisplayName": "Ana",
                    "authorChannelId": {"value": "UCviewer"},
                    "textDisplay": "hello",
                    "likeCount": 0,
                    "publishedAt": "2026-07-13T10:00:00Z",
                    "updatedAt": "2026-07-13T10:00:00Z",
                },
            },
        },
        "replies": {"comments": []},
    }


class _FakeYouTube:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self._items = items if items is not None else [_thread_item("c1")]
        self.thread_calls = 0

    def list_comment_threads(self, **kwargs: Any) -> dict[str, Any]:
        self.thread_calls += 1
        if kwargs.get("moderation_status", "published") != "published":
            return {"items": []}
        return {"items": self._items}

    def list_comment_replies(self, **kwargs: Any) -> dict[str, Any]:
        return {"items": []}

    def get_video_titles(self, *, video_ids: list[str]) -> dict[str, str]:
        return {vid: f"Title {vid}" for vid in video_ids}


ACTOR = ("stdio", "local")


def test_digest_syncs_counts_and_titles(make_deps: Callable[..., Any]) -> None:
    deps = make_deps(youtube=_FakeYouTube())
    result = comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"][0]
    assert row["channel"] == "alpha"
    assert row["unread"] == 1
    assert row["by_video"] == [
        {"video_id": "vidA", "title": "Title vidA", "unread": 1, "unanswered": 1}
    ]
    assert result.data["failures"] == []


def test_digest_isolates_per_channel_failures(
    make_deps: Callable[..., Any], channel: ChannelConfig
) -> None:
    bad = ChannelConfig(
        alias="mystery",
        channel_id="UCmystery123",
        gcp_project_id="p",
        quota_per_day=10_000,
        oauth_scopes=[],
    )
    # token_store fixture only holds a grant for `alpha` -> mystery fails oauth.
    deps = make_deps(
        youtube=_FakeYouTube(),
        registry_channels={channel.alias: channel, bad.alias: bad},
    )
    result = comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    assert isinstance(result, ToolResultSuccess)
    assert [r["channel"] for r in result.data["channels"]] == ["alpha"]
    assert result.data["failures"][0]["alias"] == "mystery"
    assert result.data["failures"][0]["code"] == "oauth_channel_expired"


def test_digest_respects_ttl(make_deps: Callable[..., Any]) -> None:
    yt = _FakeYouTube()
    deps = make_deps(youtube=yt)
    comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    calls_after_first = yt.thread_calls
    comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    assert yt.thread_calls == calls_after_first  # fresh mirror -> no re-sync


def test_digest_chunks_more_than_fifty_videos_to_get_video_titles(
    make_deps: Callable[..., Any],
) -> None:
    items = [_thread_item(f"c{i}", video=f"vid{i}") for i in range(60)]

    class _ManyVideosYT(_FakeYouTube):
        def __init__(self, items: list[dict[str, Any]]) -> None:
            super().__init__(items)
            self.batches: list[int] = []

        def get_video_titles(self, *, video_ids: list[str]) -> dict[str, str]:
            self.batches.append(len(video_ids))
            return {vid: f"Title {vid}" for vid in video_ids}

    yt = _ManyVideosYT(items)
    deps = make_deps(youtube=yt)
    result = comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    assert isinstance(result, ToolResultSuccess)
    assert sum(yt.batches) == 60  # every video's title still resolved
    assert all(batch <= 50 for batch in yt.batches)  # videos.list id= caps at 50
    assert len(yt.batches) > 1  # actually chunked, not one oversized call


def test_digest_survives_video_title_fetch_failure(make_deps: Callable[..., Any]) -> None:
    # Titles are garnish (matches run_list_comments' treatment): a failure
    # resolving them must not fail the whole channel's digest.
    class _FailingTitlesYT(_FakeYouTube):
        def get_video_titles(self, *, video_ids: list[str]) -> dict[str, str]:
            raise UpstreamError(operation="videos.list", http_status=500, message="boom")

    deps = make_deps(youtube=_FailingTitlesYT())
    result = comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    assert isinstance(result, ToolResultSuccess)
    row = result.data["channels"][0]
    assert row["by_video"][0]["title"] == "vidA"  # falls back to the raw id
    assert result.data["failures"] == []


def test_list_comments_header_and_items(make_deps: Callable[..., Any]) -> None:
    deps = make_deps(youtube=_FakeYouTube())
    result = comments_service.run_list_comments(deps=deps, channel="alpha", actor=ACTOR)
    assert isinstance(result, ToolResultSuccess)
    assert result.data["filter"] == "unread"
    assert result.data["total_matching"] == 1
    assert result.data["returned"] == 1
    item = result.data["items"][0]
    assert item["id"] == "c1"
    assert item["video_title"] == "Title vidA"
    assert "state" not in item  # implied by the filter


@pytest.mark.parametrize(
    "kwargs",
    [
        {"only": "recent"},
        {"order": "views"},
        {"page_size": 51},
        {"page_size": 0},
        {"page": 0},
    ],
)
def test_list_comments_validation(
    make_deps: Callable[..., Any], kwargs: dict[str, Any]
) -> None:
    deps = make_deps(youtube=_FakeYouTube())
    result = comments_service.run_list_comments(
        deps=deps, channel="alpha", actor=ACTOR, **kwargs
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_thread_not_found(make_deps: Callable[..., Any]) -> None:
    deps = make_deps(youtube=_FakeYouTube())
    result = comments_service.run_get_comment_thread(
        deps=deps, channel="alpha", comment_id="nope", actor=ACTOR
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.NOT_FOUND


def test_thread_fetches_replies_live_even_when_mirror_shows_zero_replies(
    make_deps: Callable[..., Any],
) -> None:
    # The mirror's total_reply_count can be stale for up to the sync TTL
    # (§4.3: "all replies (live fetch)"); gating the live fetch on that stale
    # count would silently return [] for a reply that landed since the last
    # sync. Mirror the thread once with 0 replies, then fetch with a client
    # that now has one.
    deps = make_deps(youtube=_FakeYouTube())  # _thread_item defaults to 0 replies
    comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)

    class _RepliedYT(_FakeYouTube):
        def list_comment_replies(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "items": [
                    {
                        "snippet": {
                            "authorChannelId": {"value": "UCviewer"},
                            "authorDisplayName": "Ana",
                            "textDisplay": "thanks!",
                            "publishedAt": "2026-07-13T12:00:00Z",
                        }
                    }
                ]
            }

    deps2 = make_deps(youtube=_RepliedYT())
    result = comments_service.run_get_comment_thread(
        deps=deps2, channel="alpha", comment_id="c1", actor=ACTOR
    )
    assert isinstance(result, ToolResultSuccess)
    assert [r["text"] for r in result.data["replies"]] == ["thanks!"]


def test_mark_requires_exactly_one_selector(make_deps: Callable[..., Any]) -> None:
    deps = make_deps(youtube=_FakeYouTube())
    neither = comments_service.run_mark_comments_reviewed(
        deps=deps, channel="alpha", actor=ACTOR
    )
    both = comments_service.run_mark_comments_reviewed(
        deps=deps, channel="alpha", ids=["c1"], all_unread=True, actor=ACTOR
    )
    for result in (neither, both):
        assert isinstance(result, ToolResultFailure)
        assert result.error.code is ErrorCode.VALIDATION_ERROR


def test_mark_then_list_shows_nothing_unread(make_deps: Callable[..., Any]) -> None:
    deps = make_deps(youtube=_FakeYouTube())
    comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    marked = comments_service.run_mark_comments_reviewed(
        deps=deps, channel="alpha", all_unread=True, actor=ACTOR
    )
    assert isinstance(marked, ToolResultSuccess)
    assert marked.data == {"marked": 1, "state": "read"}
    result = comments_service.run_list_comments(deps=deps, channel="alpha", actor=ACTOR)
    assert isinstance(result, ToolResultSuccess)
    assert result.data["total_matching"] == 0


def test_mark_empty_ids_with_all_unread_still_marks_all(make_deps: Callable[..., Any]) -> None:
    # ids=[] + all_unread=True passes the "exactly one selector" validation
    # (has_ids is False for []), but the store's expanding `IN ()` matched nothing,
    # so it silently marked 0. The service must treat [] as "no ids"
    # so all_unread wins.
    deps = make_deps(youtube=_FakeYouTube())
    comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)
    marked = comments_service.run_mark_comments_reviewed(
        deps=deps, channel="alpha", ids=[], all_unread=True, actor=ACTOR
    )
    assert isinstance(marked, ToolResultSuccess)
    assert marked.data == {"marked": 1, "state": "read"}


def test_digest_surfaces_the_quota_warning_it_was_given(
    make_deps: Callable[..., Any], channel: ChannelConfig, engine: Any
) -> None:
    """A near-exhausted bucket must warn through the digest too.

    `charge_quota` returns the ledger's soft warning and the digest dropped it
    on the floor, so the two comments tools that spend the most units were the
    two that never told anyone the bucket was nearly empty.
    """
    from sqlalchemy import text

    from tubekit.ratelimit.buckets import bucket_key
    from tubekit.ratelimit.ledger import SOFT_WARNING_THRESHOLD, ensure_bucket

    deps = make_deps(youtube=_FakeYouTube())
    bkey = bucket_key(channel, api="data")
    ensure_bucket(engine, bucket_key=bkey, quota_per_day=channel.quota_per_day)
    # Leave less than the soft-warning threshold available.
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE quota_buckets SET units_used = :u WHERE bucket_key = :k"),
            {"u": channel.quota_per_day - (SOFT_WARNING_THRESHOLD - 100), "k": bkey},
        )

    result = comments_service.run_get_comments_digest(deps=deps, actor=ACTOR)

    assert isinstance(result, ToolResultSuccess)
    assert result.data["_quota_warning"] is not None
    assert result.data["_quota_warning"]["remaining"] < SOFT_WARNING_THRESHOLD
