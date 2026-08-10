"""Comments inbox services (spec 2026-07-14 §4). Read + local triage state.

All four run_* follow the canonical resolve -> oauth -> quota order
(services/_common.py). ``run_mark_comments_reviewed`` is local-only (0 units,
no upstream call), so it deliberately skips oauth_preflight and charge_quota —
a dead grant must not block triage of already-mirrored data.
"""

from __future__ import annotations

from typing import Any

from tubekit import clock
from tubekit.comments import projection, store, sync
from tubekit.models.cfg import ChannelConfig
from tubekit.models.envelope import (
    ErrorCode,
    ToolError,
    ToolResult,
    ToolResultFailure,
    ToolResultSuccess,
)
from tubekit.oauth.errors import ChannelOAuthExpired
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.services._common import (
    charge_quota,
    oauth_preflight,
    require_page_size,
    resolve_channel,
    success_with_quota,
)
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import ValidationError, to_tool_error
from tubekit.upstream.errors import UpstreamError

_TOOL_DIGEST = "get_comments_digest"
_TOOL_LIST = "list_comments"
_TOOL_THREAD = "get_comment_thread"

_VALID_ONLY = ("unread", "unanswered", "held", "spam", "flagged", "all")
_VALID_ORDER = ("time", "likes")
_VALID_MARK_STATES = ("read", "flagged_for_reply", "unread")
# Cap on reply pages fetched by get_comment_thread, aligned with the tool's
# quota cost (2 units, ratelimit/costs.py): one comments.list per page, so the
# ledger is exact rather than undercounting a silent 5-page fetch.
_THREAD_REPLY_PAGES = 2
_TITLE_BATCH = 50  # videos.list's `id` param caps at 50 comma-separated ids


def _sync_if_stale(deps: ServiceDeps, cfg: ChannelConfig, *, force: bool) -> None:
    now = clock.now_unix()
    if force or sync.is_stale(deps.engine, channel_alias=cfg.alias, now_unix=now):
        sync.sync_channel(
            deps.engine,
            deps.youtube_for(cfg.alias),
            channel_alias=cfg.alias,
            channel_id=cfg.channel_id,
            now_unix=now,
        )


def _titles_for(
    deps: ServiceDeps, cfg: ChannelConfig, video_ids: list[str]
) -> dict[str, str]:
    """Resolve titles for ``video_ids``, batched under the API's 50-id cap.

    Titles are garnish, not the payload: a fetch failure (or an oversized
    batch that would otherwise error upstream) must not fail the caller —
    callers fall back to the raw video id.
    """
    titles = store.cached_video_titles(deps.engine, video_ids=video_ids)
    missing = [vid for vid in video_ids if vid not in titles]
    if missing:
        try:
            fetched: dict[str, str] = {}
            for i in range(0, len(missing), _TITLE_BATCH):
                batch = missing[i : i + _TITLE_BATCH]
                fetched.update(deps.youtube_for(cfg.alias).get_video_titles(video_ids=batch))
            store.store_video_titles(deps.engine, channel_alias=cfg.alias, titles=fetched)
            titles.update(fetched)
        except UpstreamError:
            pass
    return titles


def _sync_meta(deps: ServiceDeps, alias: str) -> dict[str, Any]:
    state = store.get_sync_state(deps.engine, channel_alias=alias)
    if state is None:
        return {"last_synced_at": None, "truncated": False}
    return {
        "last_synced_at": projection.iso_utc(state.last_synced_at),
        "truncated": state.truncated,
    }


def run_get_comments_digest(
    *,
    deps: ServiceDeps,
    channels: list[str] | None = None,
    force_sync: bool = False,
    actor: tuple[str, str],
) -> ToolResult:
    aliases = channels if channels is not None else list(deps.registry.aliases())
    scope = deps.token_scope
    if scope is not None:
        aliases = [a for a in aliases if scope.allows(channel=a, tool=_TOOL_DIGEST)]
    if not aliases:
        return to_tool_error(
            ValidationError("no channels to digest", details={"channels": channels})
        )

    rows: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    quota_warnings: list[dict[str, Any]] = []
    for alias in aliases:
        try:
            cfg = resolve_channel(deps, alias)
            oauth_preflight(deps, cfg)
            outcome = charge_quota(deps, cfg, tool=_TOOL_DIGEST)
            # Collected right after the charge, before the sync/title calls that
            # may raise and `continue`: the units are already spent by then, so a
            # channel that fails later must not swallow its own warning.
            if outcome.quota_warning is not None:
                quota_warnings.append(outcome.quota_warning)
            _sync_if_stale(deps, cfg, force=force_sync)
            counts = store.digest_counts(deps.engine, channel_alias=alias)
            titles = _titles_for(
                deps, cfg, [video["video_id"] for video in counts["by_video"]]
            )
        except (ValidationError, ChannelOAuthExpired, QuotaExceeded, UpstreamError) as exc:
            failure = to_tool_error(exc)
            failures.append(
                {
                    "alias": alias,
                    "code": failure.error.code.value,
                    "message": failure.error.message,
                }
            )
            continue
        rows.append(
            {
                "channel": alias,
                "unread": counts["unread"],
                "unanswered": counts["unanswered"],
                "held": counts["held"],
                "likely_spam": counts["likely_spam"],
                "by_video": [
                    {
                        "video_id": video["video_id"],
                        "title": titles.get(video["video_id"], video["video_id"]),
                        "unread": video["unread"],
                        "unanswered": video["unanswered"],
                    }
                    for video in counts["by_video"]
                ],
                **_sync_meta(deps, alias),
            }
        )

    if not rows:
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.UPSTREAM_ERROR,
                message="every channel in the digest failed",
                details={"channels_failed": len(failures), "failures": failures},
            )
        )
    # One charge per channel, so report the most urgent — same rule as
    # get_portfolio_report, which iterates channels the same way.
    return success_with_quota(
        {"channels": rows, "failures": failures},
        None,
        warning=(
            min(quota_warnings, key=lambda w: w["remaining"]) if quota_warnings else None
        ),
    )


def run_list_comments(
    *,
    deps: ServiceDeps,
    channel: str,
    video_id: str | None = None,
    only: str = "unread",
    search: str | None = None,
    order: str = "time",
    page_size: int = 20,
    page: int = 1,
    actor: tuple[str, str],
) -> ToolResult:
    try:
        if only not in _VALID_ONLY:
            raise ValidationError(
                message=f"only must be one of {_VALID_ONLY}",
                details={"field": "only", "value": only},
            )
        if order not in _VALID_ORDER:
            raise ValidationError(
                message=f"order must be one of {_VALID_ORDER}",
                details={"field": "order", "value": order},
            )
        require_page_size(page_size)
        if page < 1:
            raise ValidationError(
                message="page must be >= 1", details={"field": "page", "value": page}
            )
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool=_TOOL_LIST)
        _sync_if_stale(deps, cfg, force=False)
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded, UpstreamError) as exc:
        return to_tool_error(exc)

    total = store.count_matching(
        deps.engine, channel_alias=cfg.alias, video_id=video_id, only=only, search=search
    )
    rows = store.query(
        deps.engine,
        channel_alias=cfg.alias,
        video_id=video_id,
        only=only,
        search=search,
        order=order,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    titles: dict[str, str] = {}
    if video_id is None and rows:
        titles = _titles_for(deps, cfg, sorted({row.video_id for row in rows}))
    include_state = only in ("all", "flagged")
    items = [
        projection.project_item(
            row,
            video_title=titles.get(row.video_id) if video_id is None else None,
            include_state=include_state,
        )
        for row in rows
    ]
    data: dict[str, Any] = {
        "channel": cfg.alias,
        "filter": only,
        "total_matching": total,
        "returned": len(items),
        "page": page,
        **_sync_meta(deps, cfg.alias),
        "items": items,
    }
    return success_with_quota(data, outcome)


def run_get_comment_thread(
    *,
    deps: ServiceDeps,
    channel: str,
    comment_id: str,
    actor: tuple[str, str],
) -> ToolResult:
    try:
        cfg = resolve_channel(deps, channel)
        oauth_preflight(deps, cfg)
        outcome = charge_quota(deps, cfg, tool=_TOOL_THREAD)
    except (ValidationError, ChannelOAuthExpired, QuotaExceeded) as exc:
        return to_tool_error(exc)

    row = store.get(deps.engine, comment_id=comment_id)
    if row is None or row.channel_alias != cfg.alias:
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.NOT_FOUND,
                message=f"comment {comment_id!r} is not in the mirror for {cfg.alias!r}"
                " — run get_comments_digest to sync, then retry",
                details={"comment_id": comment_id},
            )
        )

    # Always fetch live (spec §4.3), never gated on the mirror's
    # total_reply_count: that mirror snapshot is stale for up to the sync TTL,
    # so a reply that landed since the last sync must still surface here.
    replies: list[dict[str, Any]] = []
    client = deps.youtube_for(cfg.alias)
    token: str | None = None
    try:
        for _ in range(_THREAD_REPLY_PAGES):
            raw = client.list_comment_replies(parent_id=comment_id, page_token=token)
            for reply in raw.get("items", []):
                snippet = reply["snippet"]
                author_channel = snippet.get("authorChannelId", {}).get("value", "")
                replies.append(
                    {
                        "author": str(snippet.get("authorDisplayName", "")),
                        "text": str(snippet.get("textDisplay", "")),
                        "published_at": str(snippet.get("publishedAt", "")),
                        "is_ours": author_channel == cfg.channel_id,
                    }
                )
            token = raw.get("nextPageToken")
            if not token:
                break
    except UpstreamError as exc:
        return to_tool_error(exc)
    replies.sort(key=lambda r: str(r["published_at"]))

    return success_with_quota(projection.project_thread(row, replies), outcome)


def run_mark_comments_reviewed(
    *,
    deps: ServiceDeps,
    channel: str,
    ids: list[str] | None = None,
    video_id: str | None = None,
    all_unread: bool = False,
    state: str = "read",
    actor: tuple[str, str],
) -> ToolResult:
    try:
        if state not in _VALID_MARK_STATES:
            raise ValidationError(
                message=f"state must be one of {_VALID_MARK_STATES}",
                details={"field": "state", "value": state},
            )
        has_ids = bool(ids)
        if has_ids == all_unread:
            raise ValidationError(
                message="pass exactly one of `ids` or `all_unread=true`",
                details={"ids": ids, "all_unread": all_unread},
            )
        cfg = resolve_channel(deps, channel)
    except ValidationError as exc:
        return to_tool_error(exc)

    marked = store.mark(
        deps.engine,
        channel_alias=cfg.alias,
        state=state,
        # [] would build an empty `IN ()` that matches nothing and silently mask
        # an all_unread request; normalize to None so the store skips the id
        # filter. Validation already rejects [] without all_unread.
        ids=ids or None,
        video_id=video_id,
        all_unread=all_unread,
    )
    return ToolResultSuccess(data={"marked": marked, "state": state})
