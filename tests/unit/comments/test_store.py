"""comments/store: upsert semantics, filters, marking, digest counts (spec §5-§7)."""

from __future__ import annotations

from sqlalchemy.engine import Engine

from tubekit.comments import store


def _put(
    engine: Engine,
    cid: str,
    *,
    video: str = "vidA",
    author: str = "Ana",
    text: str = "hello",
    likes: int = 0,
    published: int = 1_000,
    replies: int = 0,
    mod: str = "published",
    replied: bool = False,
    alias: str = "alpha",
) -> None:
    store.upsert_thread(
        engine,
        comment_id=cid,
        channel_alias=alias,
        video_id=video,
        author_name=author,
        author_channel_id="UCviewer",
        comment_text=text,
        like_count=likes,
        published_at=published,
        updated_at=published,
        total_reply_count=replies,
        moderation_status=mod,
        replied_by_us=replied,
        now_unix=2_000,
    )


def test_insert_defaults_to_unread(engine: Engine) -> None:
    _put(engine, "c1")
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.local_state == "unread"
    assert row.first_seen_at == 2_000
    assert row.deleted_upstream is False


def test_upsert_refreshes_facts_but_keeps_local_state(engine: Engine) -> None:
    _put(engine, "c1", text="v1")
    assert store.mark(engine, channel_alias="alpha", state="read", ids=["c1"]) == 1
    _put(engine, "c1", text="v2 edited", likes=5)
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.text == "v2 edited"
    assert row.like_count == 5
    assert row.local_state == "read"  # never regressed by a sync upsert
    assert row.first_seen_at == 2_000


def test_mark_read_records_reply_count_baseline(engine: Engine) -> None:
    _put(engine, "c1", replies=3)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"], now_unix=3_000)
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.reply_count_at_read == 3
    assert row.state_changed_at == 3_000
    # undo clears the baseline
    store.mark(engine, channel_alias="alpha", state="unread", ids=["c1"])
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.reply_count_at_read is None


def test_mark_all_unread_scoped_to_video(engine: Engine) -> None:
    _put(engine, "c1", video="vidA")
    _put(engine, "c2", video="vidB")
    marked = store.mark(
        engine, channel_alias="alpha", state="read", all_unread=True, video_id="vidA"
    )
    assert marked == 1
    row2 = store.get(engine, comment_id="c2")
    assert row2 is not None
    assert row2.local_state == "unread"


def test_query_filters(engine: Engine) -> None:
    _put(engine, "c1")                                  # unread published
    _put(engine, "c2", mod="heldForReview")             # held
    _put(engine, "c3", mod="likelySpam")                # spam
    _put(engine, "c4", replied=True)                    # answered
    store.mark(engine, channel_alias="alpha", state="read", ids=["c4"])

    unread = store.query(engine, channel_alias="alpha", only="unread", limit=10, offset=0)
    assert {r.comment_id for r in unread} == {"c1"}
    held = store.query(engine, channel_alias="alpha", only="held", limit=10, offset=0)
    assert {r.comment_id for r in held} == {"c2"}
    spam = store.query(engine, channel_alias="alpha", only="spam", limit=10, offset=0)
    assert {r.comment_id for r in spam} == {"c3"}
    everything = store.query(engine, channel_alias="alpha", only="all", limit=10, offset=0)
    assert len(everything) == 4


def test_unanswered_excludes_triaged_read(engine: Engine) -> None:
    _put(engine, "c1")                 # unread, no reply -> unanswered
    _put(engine, "c2")                 # will be read without reply -> NOT unanswered
    _put(engine, "c3", replied=True)   # replied -> NOT unanswered
    store.mark(engine, channel_alias="alpha", state="read", ids=["c2"])
    rows = store.query(engine, channel_alias="alpha", only="unanswered", limit=10, offset=0)
    assert {r.comment_id for r in rows} == {"c1"}


def test_query_search_order_pagination(engine: Engine) -> None:
    _put(engine, "c1", text="love this channel", published=100, likes=1)
    _put(engine, "c2", text="hello from Chile", published=200, likes=9)
    _put(engine, "c3", text="hello again", published=300, likes=5)

    hits = store.query(
        engine, channel_alias="alpha", only="all", search="hello", limit=10, offset=0
    )
    assert {r.comment_id for r in hits} == {"c2", "c3"}

    by_time = store.query(engine, channel_alias="alpha", only="all", limit=2, offset=0)
    assert [r.comment_id for r in by_time] == ["c3", "c2"]  # newest first
    page2 = store.query(engine, channel_alias="alpha", only="all", limit=2, offset=2)
    assert [r.comment_id for r in page2] == ["c1"]

    by_likes = store.query(
        engine, channel_alias="alpha", only="all", order="likes", limit=3, offset=0
    )
    assert [r.comment_id for r in by_likes] == ["c2", "c3", "c1"]

    assert store.count_matching(engine, channel_alias="alpha", only="all") == 3
    assert store.count_matching(engine, channel_alias="alpha", only="all", search="hello") == 2


def test_deleted_upstream_hidden_everywhere(engine: Engine) -> None:
    _put(engine, "c1")
    _put(engine, "c2")
    assert store.mark_deleted(engine, channel_alias="alpha", ids=["c1"]) == 1
    rows = store.query(engine, channel_alias="alpha", only="all", limit=10, offset=0)
    assert {r.comment_id for r in rows} == {"c2"}
    counts = store.digest_counts(engine, channel_alias="alpha")
    assert counts["unread"] == 1


def test_digest_counts(engine: Engine) -> None:
    _put(engine, "c1", video="vidA")                       # unread + unanswered
    _put(engine, "c2", video="vidA", replied=True)         # unread, answered
    _put(engine, "c3", video="vidB", mod="heldForReview")  # held
    _put(engine, "c4", video="vidB", mod="likelySpam")     # spam
    _put(engine, "c5", video="vidC")
    store.mark(engine, channel_alias="alpha", state="read", ids=["c5"])

    counts = store.digest_counts(engine, channel_alias="alpha")
    assert counts["unread"] == 2
    assert counts["unanswered"] == 1
    assert counts["held"] == 1
    assert counts["likely_spam"] == 1
    # by_video: only videos with unread>0 or unanswered>0; vidC fully triaged -> absent
    assert {v["video_id"] for v in counts["by_video"]} == {"vidA"}
    vid_a = counts["by_video"][0]
    assert vid_a["unread"] == 2
    assert vid_a["unanswered"] == 1


def test_sync_state_roundtrip(engine: Engine) -> None:
    assert store.get_sync_state(engine, channel_alias="alpha") is None
    store.set_sync_state(
        engine, channel_alias="alpha", last_synced_at=5_000, threads_seen=7, truncated=False
    )
    st = store.get_sync_state(engine, channel_alias="alpha")
    assert st is not None
    assert (st.last_synced_at, st.threads_seen, st.truncated) == (5_000, 7, False)
    store.set_sync_state(
        engine, channel_alias="alpha", last_synced_at=6_000, threads_seen=9, truncated=True
    )
    st = store.get_sync_state(engine, channel_alias="alpha")
    assert st is not None
    assert (st.last_synced_at, st.threads_seen, st.truncated) == (6_000, 9, True)


def test_video_title_cache_roundtrip(engine: Engine) -> None:
    assert store.cached_video_titles(engine, video_ids=["vidA"]) == {}
    store.store_video_titles(
        engine, channel_alias="alpha", titles={"vidA": "Café", "vidB": "Zürich"}
    )
    got = store.cached_video_titles(engine, video_ids=["vidA", "vidB", "vidZ"])
    assert got == {"vidA": "Café", "vidB": "Zürich"}


def test_resnapshot_baseline_advances_reply_count_at_read_when_still_read(
    engine: Engine,
) -> None:
    _put(engine, "c1", replies=1)
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"], now_unix=3_000)
    row = store.get(engine, comment_id="c1")
    assert row is not None and row.reply_count_at_read == 1

    store.resnapshot_baseline(engine, comment_id="c1", total_reply_count=2)
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.reply_count_at_read == 2
    assert row.local_state == "read"  # unlike mark(), does not touch local_state


def test_resnapshot_baseline_is_noop_when_not_read(engine: Engine) -> None:
    _put(engine, "c1", replies=1)  # local_state defaults to "unread"
    store.resnapshot_baseline(engine, comment_id="c1", total_reply_count=5)
    row = store.get(engine, comment_id="c1")
    assert row is not None
    assert row.reply_count_at_read is None


def test_search_treats_like_wildcards_as_literals(engine: Engine) -> None:
    # `%` and `_` in the search term are matched literally, not as LIKE wildcards
    #: before escaping, search="a%b" matched "axxxb" and "a_b"
    # matched "axb", so a term with a wildcard could not be searched at all.
    _put(engine, "c1", text="a%b literal percent")
    _put(engine, "c2", text="axxxb wildcard span")
    _put(engine, "c3", text="a_b literal underscore")
    _put(engine, "c4", text="axb single char")

    pct = store.query(engine, channel_alias="alpha", only="all", search="a%b", limit=10, offset=0)
    assert [r.comment_id for r in pct] == ["c1"]

    und = store.query(engine, channel_alias="alpha", only="all", search="a_b", limit=10, offset=0)
    assert [r.comment_id for r in und] == ["c3"]

    # count_matching shares _where, so it escapes identically.
    assert store.count_matching(engine, channel_alias="alpha", only="all", search="a%b") == 1


def test_upsert_threads_bulk_inserts_and_refreshes_in_one_transaction(engine: Engine) -> None:
    # The sync engine batches all thread upserts into one transaction instead of
    # one BEGIN IMMEDIATE per thread. The bulk path must match the
    # single-row upsert: insert new rows unread, refresh API facts on conflict
    # while preserving local_state.
    _put(engine, "c1", text="v1")
    store.mark(engine, channel_alias="alpha", state="read", ids=["c1"])
    store.upsert_threads(
        engine,
        rows=[
            _upsert_row("c1", text="v1 edited", likes=7),  # existing -> refresh facts
            _upsert_row("c2", text="brand new"),            # new -> unread
        ],
    )
    c1 = store.get(engine, comment_id="c1")
    c2 = store.get(engine, comment_id="c2")
    assert c1 is not None and c1.text == "v1 edited" and c1.like_count == 7
    assert c1.local_state == "read"  # upsert never clobbers our triage state
    assert c2 is not None and c2.local_state == "unread"


def _upsert_row(cid: str, *, text: str = "hello", likes: int = 0) -> dict[str, object]:
    return {
        "comment_id": cid,
        "channel_alias": "alpha",
        "video_id": "vidA",
        "author_name": "Ana",
        "author_channel_id": "UCviewer",
        "comment_text": text,
        "like_count": likes,
        "published_at": 1_000,
        "updated_at": 1_000,
        "total_reply_count": 0,
        "moderation_status": "published",
        "replied_by_us": False,
    }
