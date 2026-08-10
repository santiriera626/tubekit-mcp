from __future__ import annotations

import pytest

from tubekit.ratelimit.costs import TOOL_QUOTA_COST, cost_for_tool


def test_exact_cost_table_matches_adr_d5() -> None:
    assert TOOL_QUOTA_COST == {
        "upload_video": 1600,
        "set_thumbnail": 50,
        "update_metadata": 50,
        "get_video_status": 1,
        "list_my_videos": 1,
        "validate_compliance": 0,
        "get_analytics": 1,
        "get_channel_report": 7,
        "get_video_report": 5,
        "get_portfolio_report": 3,
        "get_comments_digest": 4,
        "list_comments": 1,
        "get_comment_thread": 2,
        "mark_comments_reviewed": 0,
        # Playlists — the Data v3 published costs, not an estimate:
        # playlists/playlistItems .list = 1, .insert/.update/.delete = 50.
        # https://developers.google.com/youtube/v3/determine_quota_cost
        "list_playlists": 1,
        "list_playlist_items": 1,
        "create_playlist": 50,
        "update_playlist": 50,
        "add_to_playlist": 50,
        "remove_from_playlist": 50,
        "reorder_playlist_item": 50,
    }


def test_cost_for_known_tool() -> None:
    assert cost_for_tool("upload_video") == 1600


def test_cost_for_unknown_tool_raises() -> None:
    with pytest.raises(KeyError):
        cost_for_tool("delete_universe")
