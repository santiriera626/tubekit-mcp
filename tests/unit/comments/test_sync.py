"""Sync engine: passes, reconciliation, replied_by_us, re-awakening (spec §6)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.engine import Engine

from tubekit.comments import store, sync

OWN = "UCowner"
NOW = 10_000


def _thread(
    cid: str,
    *,
    video: str = "vidA",
    text: str = "hello",
    author_ch: str = "UCviewer",
    published: str = "2026-07-13T10:00:00Z",
    total_replies: int = 0,
    embedded_authors: list[str] | None = None,
) -> dict[str, Any]:
    """Minimal commentThreads.list item in the real API shape."""
    return {
        "id": cid,
        "snippet": {
            "videoId": video,
            "totalReplyCount": total_replies,
            "topLevelComment": {
                "id": cid,
                "snippet": {
                    "authorDisplayName": "Ana",
                    "authorChannelId": {"value": author_ch},
                    "textDisplay": text,
                    "likeCount": 2,
                    "publishedAt": published,
                    "updatedAt": published,
                },
            },
        },
        "replies": {
            "comments": [
                {
                    "snippet": {
                        "authorChannelId": {"value": a},
                        "publishedAt": f"2026-07-13T11:00:0{i}Z",
                    }
                }
                for i, a in enumerate(embedded_authors or [])
            ]
        },
    }


def _reply(author_ch: str, published: str) -> dict[str, Any]:
    return {
        "snippet": {
            "authorChannelId": {"value": author_ch},
            "authorDisplayName": "x",
            "textDisplay": "r",
            "publishedAt": published,
        }
    }


class _FakeYT:
    """pages[status] is a list of raw pages.

    ``replies[parent_id]`` is one raw page (flat list of items, no
    pagination). ``reply_pages[parent_id]`` is a list of raw pages, chained
    via ``nextPageToken`` like ``pages`` — use it to simulate a multi-page
    (possibly truncated) reply fetch. At most one of the two may be given
    for the same parent_id.
    """

    def __init__(
        self,
        pages: dict[str, list[dict[str, Any]]],
        replies: dict[str, list[dict[str, Any]]] | None = None,
        reply_pages: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self._pages = pages
        self._replies = replies or {}
        self._reply_pages = reply_pages or {}
        self.thread_calls = 0
        self.reply_calls: list[str] = []

    def list_comment_threads(
        self,
        *,
        channel_id: str,
        moderation_status: str = "published",
        page_token: str | None = None,
        max_results: int = 100,
    ) -> dict[str, Any]:
        self.thread_calls += 1
        pages = self._pages.get(moderation_status, [{"items": []}])
        index = 0 if page_token is None else int(page_token)
        page = dict(pages[index])
        if index + 1 < len(pages):
            page["nextPageToken"] = str(index + 1)
        return page

    def list_comment_replies(
        self, *, parent_id: str, page_token: str | None = None, max_results: int = 100
    ) -> dict[str, Any]:
        self.reply_calls.append(parent_id)
        if parent_id in self._reply_pages:
            pages = self._reply_pages[parent_id]
            index = 0 if page_token is None else int(page_token)
            page = dict(pages[index])
            if index + 1 < len(pages):
                page["nextPageToken"] = str(index + 1)
            return page
        return {"items": self._replies.get(parent_id, [])}


def test_new_threads_inserted_unread_across_passes(engine: Engine) -> None:
    yt = _FakeYT({
        "published": [{"items": [_thread("c1")]}],
        "heldForReview": [{"items": [_thread("c2")]}],
        "likelySpam": [{"items": [_thread("c3")]}],
    })
    outcome = sync.sync_channel(
        engine, yt, channel_alias="alpha", channel_id=OWN, now_unix=NOW
    )
    assert outcome.threads_seen == 3
    row = store.get(engine, comment_id="c2")
    assert row is not None
    assert row.moderation_status == "heldForReview"
    assert row.local_state == "unread"
    st = store.get_sync_state(engine, channel_alias="alpha")
    assert st is not None
    assert st.last_synced_at == NOW


def test_deletion_detected_when_absent_from_all_passes(engine: Engine) -> None:
    yt1 = _FakeYT({"published": [{"items": [_thread("c1"), _thread("c2")]}]})
    sync.sync_channel(engine, yt1, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    yt2 = _FakeYT({"published": [{"items": [_thread("c1")]}]})
    sync.sync_channel(engine, yt2, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 1)
    row = store.get(engine, comment_id="c2")
    assert row is not None
    assert row.deleted_upstream is True


def test_replied_by_us_from_embedded_and_complete_lists(engine: Engine) -> None:
    yt = _FakeYT({
        "published": [{"items": [
            _thread("c1", total_replies=1, embedded_authors=[OWN]),
            _thread("c2", total_replies=1, embedded_authors=["UCother"]),
        ]}],
    })
    sync.sync_channel(engine, yt, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    r1 = store.get(engine, comment_id="c1")
    r2 = store.get(engine, comment_id="c2")
    assert r1 is not None and r1.replied_by_us is True
    assert r2 is not None and r2.replied_by_us is False
    assert yt.reply_calls == []  # nothing was ambiguous


def test_ambiguous_subset_resolved_via_full_fetch(engine: Engine) -> None:
    # 3 replies but only 1 embedded (not ours) -> ambiguous -> full fetch finds ours
    yt = _FakeYT(
        {"published": [{"items": [
            _thread("c1", total_replies=3, embedded_authors=["UCother"]),
        ]}]},
        replies={"c1": [
            _reply("UCother", "2026-07-13T11:00:00Z"),
            _reply(OWN, "2026-07-13T11:30:00Z"),
            _reply("UCother", "2026-07-13T10:30:00Z"),
        ]},
    )
    sync.sync_channel(engine, yt, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.replied_by_us is True
    assert yt.reply_calls == ["c1"]


def test_read_thread_reopens_on_new_foreign_reply(engine: Engine) -> None:
    yt1 = _FakeYT({"published": [{"items": [_thread("c1", total_replies=0)]}]})
    sync.sync_channel(engine, yt1, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"])

    yt2 = _FakeYT(
        {"published": [{"items": [
            _thread("c1", total_replies=1, embedded_authors=["UCother"]),
        ]}]},
        replies={"c1": [_reply("UCother", "2026-07-14T09:00:00Z")]},
    )
    outcome = sync.sync_channel(
        engine, yt2, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 100
    )
    assert outcome.reopened == 1
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.local_state == "unread"


def test_read_thread_stays_read_when_new_reply_is_ours(engine: Engine) -> None:
    yt1 = _FakeYT({"published": [{"items": [_thread("c1", total_replies=0)]}]})
    sync.sync_channel(engine, yt1, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"])

    yt2 = _FakeYT(
        {"published": [{"items": [
            _thread("c1", total_replies=1, embedded_authors=[OWN]),
        ]}]},
        replies={"c1": [_reply(OWN, "2026-07-14T09:00:00Z")]},
    )
    outcome = sync.sync_channel(
        engine, yt2, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 100
    )
    assert outcome.reopened == 0
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.local_state == "read"
    assert row.replied_by_us is True


def test_read_and_replied_thread_stops_draining_budget_on_next_sync(engine: Engine) -> None:
    # Same flow as test_read_thread_stays_read_when_new_reply_is_ours, plus a
    # THIRD sync with nothing new upstream: the earlier resolution must have
    # re-snapshotted the baseline, so this sync neither re-fetches nor spends
    # ambiguity budget on a thread that's already known-resolved.
    yt1 = _FakeYT({"published": [{"items": [_thread("c1", total_replies=0)]}]})
    sync.sync_channel(engine, yt1, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"])

    yt2 = _FakeYT(
        {"published": [{"items": [
            _thread("c1", total_replies=1, embedded_authors=[OWN]),
        ]}]},
        replies={"c1": [_reply(OWN, "2026-07-14T09:00:00Z")]},
    )
    sync.sync_channel(engine, yt2, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 100)

    yt3 = _FakeYT(
        {"published": [{"items": [
            _thread("c1", total_replies=1, embedded_authors=[OWN]),
        ]}]},
    )
    outcome = sync.sync_channel(
        engine, yt3, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 200
    )
    assert yt3.reply_calls == []  # baseline already matches: no fetch needed
    assert outcome.reopened == 0
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.local_state == "read"
    assert row.reply_count_at_read == 1


def test_budget_exhausted_ambiguous_and_reopen_pending_still_reopens(engine: Engine) -> None:
    # A thread that is BOTH ambiguous (partial embedded evidence) AND pending
    # a reopen-check must still reopen when the budget runs out — not fall
    # through the `elif ambiguous` branch and silently drop needs_reopen_check.
    yt1 = _FakeYT({"published": [{"items": [_thread("c1", total_replies=0)]}]})
    sync.sync_channel(engine, yt1, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"])

    # 3 total replies, only 1 embedded (not ours) -> ambiguous=True; total grew
    # past baseline(0) -> needs_reopen_check=True. Budget forced to 0 up front
    # by burning it on decoy threads ahead of c1 in the same page.
    decoys = [
        _thread(f"decoy{i}", total_replies=2, embedded_authors=["UCother"])
        for i in range(sync.AMBIGUITY_BUDGET)
    ]
    yt2 = _FakeYT(
        {"published": [{"items": [
            *decoys,
            _thread("c1", total_replies=3, embedded_authors=["UCother"]),
        ]}]},
        replies={f"decoy{i}": [_reply("UCother", "2026-07-14T09:00:00Z")] for i in range(
            sync.AMBIGUITY_BUDGET
        )},
    )
    outcome = sync.sync_channel(
        engine, yt2, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 100
    )
    assert outcome.reopened == 1
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.local_state == "unread"


def test_truncated_reply_fetch_never_regresses_replied_to_false(engine: Engine) -> None:
    yt1 = _FakeYT({"published": [{"items": [
        _thread("c1", total_replies=1, embedded_authors=[OWN]),
    ]}]})
    sync.sync_channel(engine, yt1, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"])

    # total_reply_count grew past baseline (needs_reopen_check) and the
    # embedded subset no longer includes us (ambiguous); the full fetch hits
    # the page cap before ever reaching our (older) reply.
    reply_pages = [
        {"items": [_reply("UCother", f"2026-07-14T09:{i:02d}:00Z")]}
        for i in range(sync._REPLY_PAGE_CAP + 1)
    ]
    yt2 = _FakeYT(
        {"published": [{"items": [
            _thread(
                "c1", total_replies=sync._REPLY_PAGE_CAP + 2, embedded_authors=["UCother"]
            ),
        ]}]},
        reply_pages={"c1": reply_pages},
    )
    sync.sync_channel(engine, yt2, channel_alias="alpha", channel_id=OWN, now_unix=NOW + 100)
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.replied_by_us is True  # never regressed on incomplete evidence
    assert row.local_state == "unread"  # can't confirm we're newest -> conservative reopen


def test_page_cap_sets_truncated(engine: Engine) -> None:
    pages = [
        {"items": [_thread(f"c{page}_{i}") for i in range(2)]}
        for page in range(sync.PAGE_CAP + 2)
    ]
    yt = _FakeYT({"published": pages})
    outcome = sync.sync_channel(
        engine, yt, channel_alias="alpha", channel_id=OWN, now_unix=NOW
    )
    assert outcome.truncated is True
    st = store.get_sync_state(engine, channel_alias="alpha")
    assert st is not None
    assert st.truncated is True


def test_items_without_video_id_are_skipped(engine: Engine) -> None:
    orphan = _thread("c1")
    del orphan["snippet"]["videoId"]  # legacy channel-discussion remnant
    yt = _FakeYT({"published": [{"items": [orphan, _thread("c2")]}]})
    sync.sync_channel(engine, yt, channel_alias="alpha", channel_id=OWN, now_unix=NOW)
    assert store.get(engine, comment_id="c1") is None
    assert store.get(engine, comment_id="c2") is not None


def test_fetch_replies_reports_truncated_when_page_cap_hit() -> None:
    pages = [
        {"items": [_reply("UCother", f"2026-07-13T11:00:0{i}Z")]}
        for i in range(sync._REPLY_PAGE_CAP + 1)
    ]
    yt = _FakeYT({}, reply_pages={"c1": pages})
    pairs, truncated = sync._fetch_replies(yt, "c1")
    assert truncated is True
    assert len(pairs) == sync._REPLY_PAGE_CAP


def test_fetch_replies_not_truncated_when_pages_exhausted() -> None:
    pages = [{"items": [_reply("UCother", "2026-07-13T11:00:00Z")]}]
    yt = _FakeYT({}, reply_pages={"c1": pages})
    pairs, truncated = sync._fetch_replies(yt, "c1")
    assert truncated is False
    assert len(pairs) == 1


def test_is_stale_ttl(engine: Engine) -> None:
    assert sync.is_stale(engine, channel_alias="alpha", now_unix=NOW) is True
    store.set_sync_state(
        engine, channel_alias="alpha", last_synced_at=NOW, threads_seen=0, truncated=False
    )
    assert sync.is_stale(engine, channel_alias="alpha", now_unix=NOW + 10) is False
    assert (
        sync.is_stale(engine, channel_alias="alpha", now_unix=NOW + sync.TTL_SECONDS + 1)
        is True
    )
