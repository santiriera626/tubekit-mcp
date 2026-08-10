"""Full re-page sync of a channel's comment threads (spec 2026-07-14 §6).

Deliberately NOT incremental: at 1 quota unit per 100-thread page, a full
re-page buys deletion detection, edits, moderation transitions and fresh
reply counts. Service-tier: no FastMCP imports.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy.engine import Engine

from tubekit.comments import store

TTL_SECONDS = 15 * 60
PAGE_CAP = 20  # per moderation pass; hitting it sets `truncated`, never silent
AMBIGUITY_BUDGET = 20  # full-thread reply fetches per sync
_REPLY_PAGE_CAP = 5
_PASSES = ("published", "heldForReview", "likelySpam")


class CommentsUpstream(Protocol):
    """Structural slice of YouTubeClient the sync engine needs."""

    def list_comment_threads(
        self,
        *,
        channel_id: str,
        moderation_status: str = "published",
        page_token: str | None = None,
        max_results: int = 100,
    ) -> dict[str, Any]: ...

    def list_comment_replies(
        self, *, parent_id: str, page_token: str | None = None, max_results: int = 100
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class SyncOutcome:
    threads_seen: int
    pages_fetched: int
    truncated: bool
    reopened: int


@dataclass(frozen=True)
class _Parsed:
    comment_id: str
    video_id: str | None
    author_name: str
    author_channel_id: str | None
    text: str
    like_count: int
    published_at: int
    updated_at: int
    total_reply_count: int
    embedded_reply_authors: list[str]


def _epoch(iso: str) -> int:
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def _parse(item: dict[str, Any]) -> _Parsed:
    thread_snippet = item["snippet"]
    top = thread_snippet["topLevelComment"]
    snippet = top["snippet"]
    embedded = [
        str(reply["snippet"].get("authorChannelId", {}).get("value", ""))
        for reply in item.get("replies", {}).get("comments", [])
    ]
    author_channel = snippet.get("authorChannelId", {}).get("value")
    return _Parsed(
        comment_id=str(top["id"]),
        video_id=thread_snippet.get("videoId"),
        author_name=str(snippet.get("authorDisplayName", "")),
        author_channel_id=None if author_channel is None else str(author_channel),
        text=str(snippet.get("textDisplay", "")),
        like_count=int(snippet.get("likeCount", 0)),
        published_at=_epoch(str(snippet["publishedAt"])),
        updated_at=_epoch(str(snippet.get("updatedAt", snippet["publishedAt"]))),
        total_reply_count=int(thread_snippet.get("totalReplyCount", 0)),
        embedded_reply_authors=embedded,
    )


def _fetch_replies(
    client: CommentsUpstream, parent_id: str
) -> tuple[list[tuple[str, int]], bool]:
    """All (author_channel_id, published_at) reply pairs for a thread.

    Returns ``(pairs, truncated)``: ``truncated`` is True when the page cap
    was hit with more pages still remaining — partial evidence that must
    never regress an already-known ``replied_by_us=True`` (spec §6), and
    can't reliably identify the true newest reply for a reopen decision.
    """
    pairs: list[tuple[str, int]] = []
    token: str | None = None
    for _ in range(_REPLY_PAGE_CAP):
        raw = client.list_comment_replies(parent_id=parent_id, page_token=token)
        for reply in raw.get("items", []):
            snippet = reply["snippet"]
            pairs.append(
                (
                    str(snippet.get("authorChannelId", {}).get("value", "")),
                    _epoch(str(snippet["publishedAt"])),
                )
            )
        token = raw.get("nextPageToken")
        if not token:
            break
    return pairs, bool(token)


def is_stale(engine: Engine, *, channel_alias: str, now_unix: int) -> bool:
    state = store.get_sync_state(engine, channel_alias=channel_alias)
    return state is None or now_unix - state.last_synced_at > TTL_SECONDS


def sync_channel(
    engine: Engine,
    client: CommentsUpstream,
    *,
    channel_alias: str,
    channel_id: str,
    now_unix: int,
) -> SyncOutcome:
    prior = store.known_rows(engine, channel_alias=channel_alias)
    seen: set[str] = set()
    pages = 0
    truncated = False
    reopened = 0
    budget = AMBIGUITY_BUDGET
    # Accumulate all mirror mutations during the I/O sweep and flush them in
    # bounded transactions afterward, so the SQLite writer lock is
    # never held across a network call.
    upsert_rows: list[dict[str, Any]] = []
    reopen_ids: list[str] = []
    resnapshots: list[tuple[str, int]] = []

    for moderation_status in _PASSES:
        token: str | None = None
        for page_index in range(PAGE_CAP + 1):
            if page_index == PAGE_CAP:
                truncated = True
                break
            raw = client.list_comment_threads(
                channel_id=channel_id,
                moderation_status=moderation_status,
                page_token=token,
            )
            pages += 1
            for item in raw.get("items", []):
                parsed = _parse(item)
                if parsed.video_id is None:
                    continue  # legacy channel-discussion remnant: not actionable
                seen.add(parsed.comment_id)
                prior_row = prior.get(parsed.comment_id)

                # replied_by_us, without lying (spec §6): embedded evidence
                # first; ambiguous subsets resolve via a bounded full fetch;
                # unresolved keeps the previous known value.
                replied = any(a == channel_id for a in parsed.embedded_reply_authors)
                complete = parsed.total_reply_count == len(parsed.embedded_reply_authors)
                ambiguous = not replied and not complete
                baseline = (
                    prior_row.reply_count_at_read
                    if prior_row is not None and prior_row.reply_count_at_read is not None
                    else (prior_row.total_reply_count if prior_row is not None else 0)
                )
                needs_reopen_check = (
                    prior_row is not None
                    and prior_row.local_state == "read"
                    and parsed.total_reply_count > baseline
                )

                reopen = False
                resnapshot_baseline = False
                if (ambiguous or needs_reopen_check) and budget > 0:
                    budget -= 1
                    replies, replies_truncated = _fetch_replies(client, parsed.comment_id)
                    if replies:
                        fetched_replied = any(author == channel_id for author, _ in replies)
                        # A truncated fetch may miss our reply on an unfetched
                        # page: fall back to the last KNOWN truth (not just this
                        # sync's embedded subset) so partial evidence can only
                        # confirm a reply, never erase one already established.
                        known_replied = (
                            prior_row.replied_by_us if prior_row is not None else False
                        )
                        replied = replied or fetched_replied or (
                            replies_truncated and known_replied
                        )
                        if needs_reopen_check:
                            if replies_truncated:
                                # Can't tell whether the true newest reply (past
                                # the page cap) is ours or a viewer's: conservative
                                # reopen, same bias as budget exhaustion below.
                                reopen = True
                            else:
                                newest_author = max(replies, key=lambda pair: pair[1])[0]
                                reopen = newest_author != channel_id
                                resnapshot_baseline = not reopen
                else:
                    # Budget exhausted: each condition is resolved independently
                    # (not elif — a thread can be both ambiguous AND pending a
                    # reopen-check at once, and both fallbacks must still apply).
                    if ambiguous:
                        replied = prior_row.replied_by_us if prior_row is not None else False
                    if needs_reopen_check:
                        # Reopen conservatively — a false unread beats silently
                        # missing a viewer's reply (spec §6).
                        reopen = True

                upsert_rows.append(
                    {
                        "comment_id": parsed.comment_id,
                        "channel_alias": channel_alias,
                        "video_id": parsed.video_id,
                        "author_name": parsed.author_name,
                        "author_channel_id": parsed.author_channel_id,
                        "comment_text": parsed.text,
                        "like_count": parsed.like_count,
                        "published_at": parsed.published_at,
                        "updated_at": parsed.updated_at,
                        "total_reply_count": parsed.total_reply_count,
                        "moderation_status": moderation_status,
                        "replied_by_us": replied,
                    }
                )
                if reopen:
                    reopen_ids.append(parsed.comment_id)
                    reopened += 1
                elif resnapshot_baseline:
                    resnapshots.append((parsed.comment_id, parsed.total_reply_count))
            token = raw.get("nextPageToken")
            if not token:
                break

    # Flush the sweep's mutations. Order matters: upsert first (an ON CONFLICT that
    # never touches local_state), then reopen (mark those threads unread), then the
    # re-read baselines — all touch disjoint columns of already-existing rows.
    store.upsert_threads(engine, rows=upsert_rows, now_unix=now_unix)
    if reopen_ids:
        store.mark(
            engine,
            channel_alias=channel_alias,
            state="unread",
            ids=reopen_ids,
            now_unix=now_unix,
        )
    for cid, trc in resnapshots:
        store.resnapshot_baseline(engine, comment_id=cid, total_reply_count=trc)

    gone = [
        comment_id
        for comment_id, row in prior.items()
        if not row.deleted_upstream and comment_id not in seen
    ]
    if not truncated:  # a truncated sweep proves nothing about absence
        store.mark_deleted(engine, channel_alias=channel_alias, ids=gone)

    store.set_sync_state(
        engine,
        channel_alias=channel_alias,
        last_synced_at=now_unix,
        threads_seen=len(seen),
        truncated=truncated,
    )
    return SyncOutcome(
        threads_seen=len(seen), pages_fetched=pages, truncated=truncated, reopened=reopened
    )
