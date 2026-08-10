"""Tool -> quota cost table (ADR D5).

Hard-coded units per tool. ``get_analytics`` is the only tool billed against
the separate Analytics bucket (``#analytics``); every other non-zero tool bills
the Data v3 bucket (``#data``). No FastMCP imports — service-tier.
"""

from __future__ import annotations

# Units consumed per successful tool call (ADR D5 table). Exact values.
TOOL_QUOTA_COST: dict[str, int] = {
    "upload_video": 1600,
    "set_thumbnail": 50,
    "update_metadata": 50,
    "get_video_status": 1,
    "list_my_videos": 1,
    "validate_compliance": 0,
    "get_analytics": 1,
    # Report tools charge a fixed nominal upstream-query count against the
    # #analytics bucket (get_portfolio_report charges per channel iterated).
    # Conscious approximation vs the variable ~3-8 real queries — ADR D5 note.
    "get_channel_report": 7,
    "get_video_report": 5,
    "get_portfolio_report": 3,
    # Comments inbox (spec 2026-07-14 §8): nominal fixed costs, ADR D5 style.
    # digest = per channel iterated (3 sync passes + bounded reply resolves).
    "get_comments_digest": 4,
    "list_comments": 1,
    "get_comment_thread": 2,
    "mark_comments_reviewed": 0,
    # Playlists. Unlike the report tools above these are NOT nominal estimates:
    # each maps 1:1 onto one Data v3 method whose cost Google publishes —
    # playlists/playlistItems .list = 1, .insert/.update/.delete = 50.
    # https://developers.google.com/youtube/v3/determine_quota_cost
    "list_playlists": 1,
    "list_playlist_items": 1,
    "create_playlist": 50,
    # update_playlist reads the current resource before writing (playlists.list,
    # 1 unit) so a partial patch cannot blank the fields it does not touch. Only
    # the write is billed — same convention as update_metadata, which also reads
    # videos.list first.
    "update_playlist": 50,
    "add_to_playlist": 50,
    "remove_from_playlist": 50,
    "reorder_playlist_item": 50,
}

def cost_for_tool(tool: str) -> int:
    """Return the quota units a single call to ``tool`` consumes.

    Raises ``KeyError`` for an unknown tool so a typo can never silently bill 0
    — the single lookup point every metered service goes through (audit #16).
    """
    return TOOL_QUOTA_COST[tool]
