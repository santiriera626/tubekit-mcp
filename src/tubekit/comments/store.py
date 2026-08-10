"""Comments mirror store (spec 2026-07-14 §5). Service-tier: no FastMCP imports.

The mirror is a triage cache, not an archive of record: YouTube stays the
source of truth. ``local_state`` (and its ``reply_count_at_read`` /
``state_changed_at`` companions) is the only data WE own — ``upsert_thread``
refreshes every API-fact column and never touches it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import bindparam, text
from sqlalchemy.engine import Engine

from tubekit import clock
from tubekit.db import transaction

# `unanswered` deliberately excludes rows triaged to `read`: marking read
# without replying is the owner's explicit "no reply needed" (spec §4.2).
_ONLY_FILTERS: dict[str, str] = {
    "unread": "local_state = 'unread' AND moderation_status = 'published'",
    "unanswered": (
        "replied_by_us = 0 AND moderation_status = 'published' "
        "AND local_state != 'read'"
    ),
    "held": "moderation_status = 'heldForReview'",
    "spam": "moderation_status = 'likelySpam'",
    "flagged": "local_state = 'flagged_for_reply'",
    "all": "1 = 1",
}

_ORDERINGS: dict[str, str] = {
    "time": "published_at DESC",
    "likes": "like_count DESC, published_at DESC",
}

_COLUMNS = (
    "comment_id, channel_alias, video_id, author_name, author_channel_id, "
    "text, like_count, published_at, updated_at, total_reply_count, "
    "moderation_status, replied_by_us, local_state, reply_count_at_read, "
    "state_changed_at, first_seen_at, deleted_upstream"
)


@dataclass(frozen=True)
class CommentRow:
    comment_id: str
    channel_alias: str
    video_id: str
    author_name: str
    author_channel_id: str | None
    text: str
    like_count: int
    published_at: int
    updated_at: int
    total_reply_count: int
    moderation_status: str
    replied_by_us: bool
    local_state: str
    reply_count_at_read: int | None
    state_changed_at: int | None
    first_seen_at: int
    deleted_upstream: bool


@dataclass(frozen=True)
class SyncState:
    last_synced_at: int
    threads_seen: int
    truncated: bool


def _row(raw: Any) -> CommentRow:
    return CommentRow(
        comment_id=str(raw.comment_id),
        channel_alias=str(raw.channel_alias),
        video_id=str(raw.video_id),
        author_name=str(raw.author_name),
        author_channel_id=None if raw.author_channel_id is None else str(raw.author_channel_id),
        text=str(raw.text),
        like_count=int(raw.like_count),
        published_at=int(raw.published_at),
        updated_at=int(raw.updated_at),
        total_reply_count=int(raw.total_reply_count),
        moderation_status=str(raw.moderation_status),
        replied_by_us=bool(raw.replied_by_us),
        local_state=str(raw.local_state),
        reply_count_at_read=(
            None if raw.reply_count_at_read is None else int(raw.reply_count_at_read)
        ),
        state_changed_at=None if raw.state_changed_at is None else int(raw.state_changed_at),
        first_seen_at=int(raw.first_seen_at),
        deleted_upstream=bool(raw.deleted_upstream),
    )


# A re-seen thread refreshes every API-fact column and clears deleted_upstream
# (it may have been a moderation transition, not a deletion — spec §6); it never
# touches local_state / reply_count_at_read (the only data WE own).
_UPSERT_SQL = text(
    "INSERT INTO comments (comment_id, channel_alias, video_id, author_name,"
    " author_channel_id, text, like_count, published_at, updated_at,"
    " total_reply_count, moderation_status, replied_by_us, local_state,"
    " first_seen_at, deleted_upstream)"
    " VALUES (:cid, :alias, :vid, :an, :acid, :txt, :likes, :pub, :upd,"
    "         :trc, :mod, :rbu, 'unread', :now, 0)"
    " ON CONFLICT(comment_id) DO UPDATE SET"
    "  author_name = excluded.author_name,"
    "  text = excluded.text,"
    "  like_count = excluded.like_count,"
    "  updated_at = excluded.updated_at,"
    "  total_reply_count = excluded.total_reply_count,"
    "  moderation_status = excluded.moderation_status,"
    "  replied_by_us = excluded.replied_by_us,"
    "  deleted_upstream = 0"
)


def _upsert_binding(row: dict[str, Any], now_unix: int) -> dict[str, Any]:
    return {
        "cid": row["comment_id"], "alias": row["channel_alias"], "vid": row["video_id"],
        "an": row["author_name"], "acid": row["author_channel_id"], "txt": row["comment_text"],
        "likes": row["like_count"], "pub": row["published_at"], "upd": row["updated_at"],
        "trc": row["total_reply_count"], "mod": row["moderation_status"],
        "rbu": 1 if row["replied_by_us"] else 0, "now": now_unix,
    }


def upsert_thread(
    engine: Engine,
    *,
    comment_id: str,
    channel_alias: str,
    video_id: str,
    author_name: str,
    author_channel_id: str | None,
    comment_text: str,
    like_count: int,
    published_at: int,
    updated_at: int,
    total_reply_count: int,
    moderation_status: str,
    replied_by_us: bool,
    now_unix: int | None = None,
) -> None:
    """Insert a new thread as `unread`, or refresh an existing one's API facts."""
    if now_unix is None:
        now_unix = clock.now_unix()
    binding = _upsert_binding(
        {
            "comment_id": comment_id, "channel_alias": channel_alias, "video_id": video_id,
            "author_name": author_name, "author_channel_id": author_channel_id,
            "comment_text": comment_text, "like_count": like_count,
            "published_at": published_at, "updated_at": updated_at,
            "total_reply_count": total_reply_count, "moderation_status": moderation_status,
            "replied_by_us": replied_by_us,
        },
        now_unix,
    )
    with transaction(engine) as conn:
        conn.execute(_UPSERT_SQL, binding)


def upsert_threads(
    engine: Engine, *, rows: list[dict[str, Any]], now_unix: int | None = None
) -> None:
    """Bulk :func:`upsert_thread`: apply every row in ONE transaction.

    The sync engine collects each thread's row during its I/O-bound sweep and
    flushes them here once, instead of a BEGIN IMMEDIATE per thread (up to
    ~6k per full sync). Each dict carries the same keys as
    ``upsert_thread``'s parameters (minus ``now_unix``); an empty list is a no-op.
    """
    if not rows:
        return
    if now_unix is None:
        now_unix = clock.now_unix()
    bindings = [_upsert_binding(row, now_unix) for row in rows]
    with transaction(engine) as conn:
        conn.execute(_UPSERT_SQL, bindings)


def get(engine: Engine, *, comment_id: str) -> CommentRow | None:
    with engine.connect() as conn:
        raw = conn.execute(
            text(f"SELECT {_COLUMNS} FROM comments WHERE comment_id = :cid"),
            {"cid": comment_id},
        ).one_or_none()
    return None if raw is None else _row(raw)


def known_rows(engine: Engine, *, channel_alias: str) -> dict[str, CommentRow]:
    """Every mirrored row for the channel (the sync engine's in-memory diff base)."""
    with engine.connect() as conn:
        raws = conn.execute(
            text(f"SELECT {_COLUMNS} FROM comments WHERE channel_alias = :alias"),
            {"alias": channel_alias},
        ).all()
    return {str(r.comment_id): _row(r) for r in raws}


def _escape_like(term: str) -> str:
    """Escape LIKE metacharacters so a literal ``%``/``_``/``\\`` in a search term
    is matched verbatim instead of acting as a wildcard (escape char ``\\``,
    declared with ``ESCAPE`` on the clause). Order matters: escape ``\\`` first."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _where(
    *, video_id: str | None, only: str, search: str | None
) -> tuple[str, dict[str, Any]]:
    clauses = ["channel_alias = :alias", "deleted_upstream = 0", _ONLY_FILTERS[only]]
    params: dict[str, Any] = {}
    if video_id is not None:
        clauses.append("video_id = :vid")
        params["vid"] = video_id
    if search is not None:
        clauses.append(
            "(text LIKE :needle ESCAPE '\\' OR author_name LIKE :needle ESCAPE '\\')"
        )
        params["needle"] = f"%{_escape_like(search)}%"
    return " AND ".join(clauses), params


def query(
    engine: Engine,
    *,
    channel_alias: str,
    video_id: str | None = None,
    only: str = "unread",
    search: str | None = None,
    order: str = "time",
    limit: int,
    offset: int,
) -> list[CommentRow]:
    where, params = _where(video_id=video_id, only=only, search=search)
    with engine.connect() as conn:
        raws = conn.execute(
            text(
                f"SELECT {_COLUMNS} FROM comments WHERE {where}"
                f" ORDER BY {_ORDERINGS[order]} LIMIT :limit OFFSET :offset"
            ),
            {**params, "alias": channel_alias, "limit": limit, "offset": offset},
        ).all()
    return [_row(r) for r in raws]


def count_matching(
    engine: Engine,
    *,
    channel_alias: str,
    video_id: str | None = None,
    only: str = "unread",
    search: str | None = None,
) -> int:
    where, params = _where(video_id=video_id, only=only, search=search)
    with engine.connect() as conn:
        n = conn.execute(
            text(f"SELECT COUNT(*) FROM comments WHERE {where}"),
            {**params, "alias": channel_alias},
        ).scalar_one()
    return int(n)


def mark(
    engine: Engine,
    *,
    channel_alias: str,
    state: str,
    ids: list[str] | None = None,
    video_id: str | None = None,
    all_unread: bool = False,
    now_unix: int | None = None,
) -> int:
    """Set ``local_state`` on explicit ids OR on every unread row (optionally
    per-video). ``read`` snapshots ``total_reply_count`` as the re-awakening
    baseline (spec §6); any other state clears it. Returns rows changed."""
    if now_unix is None:
        now_unix = clock.now_unix()
    clauses = ["channel_alias = :alias", "deleted_upstream = 0"]
    params: dict[str, Any] = {"alias": channel_alias, "state": state, "now": now_unix}
    if ids is not None:
        clauses.append("comment_id IN :ids")
    if all_unread:
        clauses.append("local_state = 'unread'")
    if video_id is not None:
        clauses.append("video_id = :vid")
        params["vid"] = video_id
    stmt = text(
        "UPDATE comments SET local_state = :state, state_changed_at = :now,"
        " reply_count_at_read ="
        "  CASE WHEN :state = 'read' THEN total_reply_count ELSE NULL END"
        f" WHERE {' AND '.join(clauses)}"
    )
    if ids is not None:
        stmt = stmt.bindparams(bindparam("ids", expanding=True))
        params["ids"] = ids
    with transaction(engine) as conn:
        result = conn.execute(stmt, params)
    return int(result.rowcount)


def resnapshot_baseline(engine: Engine, *, comment_id: str, total_reply_count: int) -> None:
    """Advance ``reply_count_at_read`` without touching ``local_state``.

    The sync engine calls this once it confirms the newest reply on an
    already-read thread is still ours: without it, ``reply_count_at_read``
    stays frozen at its original snapshot and ``needs_reopen_check`` (spec §6)
    would re-trigger on every future sync, permanently draining the
    ambiguity budget on a thread that never actually needs re-checking. A
    no-op if the row is no longer ``read`` (e.g. reopened concurrently).
    """
    with transaction(engine) as conn:
        conn.execute(
            text(
                "UPDATE comments SET reply_count_at_read = :trc"
                " WHERE comment_id = :cid AND local_state = 'read'"
            ),
            {"trc": total_reply_count, "cid": comment_id},
        )


def mark_deleted(engine: Engine, *, channel_alias: str, ids: list[str]) -> int:
    if not ids:
        return 0
    stmt = text(
        "UPDATE comments SET deleted_upstream = 1"
        " WHERE channel_alias = :alias AND comment_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    with transaction(engine) as conn:
        result = conn.execute(stmt, {"alias": channel_alias, "ids": ids})
    return int(result.rowcount)


def digest_counts(engine: Engine, *, channel_alias: str) -> dict[str, Any]:
    """The 4 digest numbers + the per-video breakdown (spec §4.1)."""
    unread = _ONLY_FILTERS["unread"]
    unanswered = _ONLY_FILTERS["unanswered"]
    with engine.connect() as conn:
        totals = conn.execute(
            text(
                "SELECT"
                f" SUM(CASE WHEN {unread} THEN 1 ELSE 0 END) AS unread,"
                f" SUM(CASE WHEN {unanswered} THEN 1 ELSE 0 END) AS unanswered,"
                " SUM(CASE WHEN moderation_status = 'heldForReview' THEN 1 ELSE 0 END)"
                "  AS held,"
                " SUM(CASE WHEN moderation_status = 'likelySpam' THEN 1 ELSE 0 END)"
                "  AS likely_spam"
                " FROM comments WHERE channel_alias = :alias AND deleted_upstream = 0"
            ),
            {"alias": channel_alias},
        ).one()
        by_video = conn.execute(
            text(
                "SELECT video_id,"
                f" SUM(CASE WHEN {unread} THEN 1 ELSE 0 END) AS unread,"
                f" SUM(CASE WHEN {unanswered} THEN 1 ELSE 0 END) AS unanswered"
                " FROM comments WHERE channel_alias = :alias AND deleted_upstream = 0"
                " GROUP BY video_id"
                " HAVING unread > 0 OR unanswered > 0"
                " ORDER BY unread DESC, unanswered DESC"
            ),
            {"alias": channel_alias},
        ).all()
    return {
        "unread": int(totals.unread or 0),
        "unanswered": int(totals.unanswered or 0),
        "held": int(totals.held or 0),
        "likely_spam": int(totals.likely_spam or 0),
        "by_video": [
            {"video_id": str(v.video_id), "unread": int(v.unread), "unanswered": int(v.unanswered)}
            for v in by_video
        ],
    }


def get_sync_state(engine: Engine, *, channel_alias: str) -> SyncState | None:
    with engine.connect() as conn:
        raw = conn.execute(
            text(
                "SELECT last_synced_at, threads_seen, truncated"
                " FROM comments_sync_state WHERE channel_alias = :alias"
            ),
            {"alias": channel_alias},
        ).one_or_none()
    if raw is None:
        return None
    return SyncState(
        last_synced_at=int(raw.last_synced_at),
        threads_seen=int(raw.threads_seen),
        truncated=bool(raw.truncated),
    )


def set_sync_state(
    engine: Engine,
    *,
    channel_alias: str,
    last_synced_at: int,
    threads_seen: int,
    truncated: bool,
) -> None:
    with transaction(engine) as conn:
        conn.execute(
            text(
                "INSERT INTO comments_sync_state"
                " (channel_alias, last_synced_at, threads_seen, truncated)"
                " VALUES (:alias, :ts, :seen, :trunc)"
                " ON CONFLICT(channel_alias) DO UPDATE SET"
                "  last_synced_at = excluded.last_synced_at,"
                "  threads_seen = excluded.threads_seen,"
                "  truncated = excluded.truncated"
            ),
            {
                "alias": channel_alias, "ts": last_synced_at,
                "seen": threads_seen, "trunc": 1 if truncated else 0,
            },
        )


def cached_video_titles(engine: Engine, *, video_ids: list[str]) -> dict[str, str]:
    if not video_ids:
        return {}
    stmt = text(
        "SELECT video_id, title FROM comments_video_cache WHERE video_id IN :vids"
    ).bindparams(bindparam("vids", expanding=True))
    with engine.connect() as conn:
        raws = conn.execute(stmt, {"vids": video_ids}).all()
    return {str(r.video_id): str(r.title) for r in raws}


def store_video_titles(
    engine: Engine,
    *,
    channel_alias: str,
    titles: dict[str, str],
    now_unix: int | None = None,
) -> None:
    if not titles:
        return
    if now_unix is None:
        now_unix = clock.now_unix()
    with transaction(engine) as conn:
        for video_id, title in titles.items():
            conn.execute(
                text(
                    "INSERT INTO comments_video_cache (video_id, channel_alias, title, cached_at)"
                    " VALUES (:vid, :alias, :title, :now)"
                    " ON CONFLICT(video_id) DO UPDATE SET"
                    "  title = excluded.title, cached_at = excluded.cached_at"
                ),
                {"vid": video_id, "alias": channel_alias, "title": title, "now": now_unix},
            )
