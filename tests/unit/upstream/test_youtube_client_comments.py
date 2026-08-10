"""list_comment_threads / list_comment_replies request the right API params
(spec 2026-07-14 §3, §6)."""

from __future__ import annotations

from typing import Any

from tubekit.upstream.youtube_client import YouTubeClient


class _FakeRequest:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def execute(self) -> dict[str, Any]:
        return self._payload


class _FakeCollection:
    """Stands in for service.commentThreads() / service.comments()."""

    def __init__(self, payload: dict[str, Any], calls: list[dict[str, Any]]) -> None:
        self._payload = payload
        self._calls = calls

    def list(self, **kwargs: Any) -> _FakeRequest:
        self._calls.append(kwargs)
        return _FakeRequest(self._payload)


class _FakeService:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.thread_calls: list[dict[str, Any]] = []
        self.reply_calls: list[dict[str, Any]] = []
        self._payload = payload

    def commentThreads(self) -> _FakeCollection:
        return _FakeCollection(self._payload, self.thread_calls)

    def comments(self) -> _FakeCollection:
        return _FakeCollection(self._payload, self.reply_calls)


def _client(fake: _FakeService) -> YouTubeClient:
    return YouTubeClient(
        refresh_token="1//rt", scopes=[], build_service=lambda **_: fake
    )


def test_list_comment_threads_params() -> None:
    fake = _FakeService({"items": [], "nextPageToken": "T2"})
    result = _client(fake).list_comment_threads(
        channel_id="UCx", moderation_status="heldForReview", page_token="T1"
    )
    assert result["nextPageToken"] == "T2"
    assert fake.thread_calls == [
        {
            "part": "snippet,replies",
            "allThreadsRelatedToChannelId": "UCx",
            "moderationStatus": "heldForReview",
            "order": "time",
            "textFormat": "plainText",
            "maxResults": 100,
            "pageToken": "T1",
        }
    ]


def test_list_comment_threads_omits_none_page_token() -> None:
    fake = _FakeService({"items": []})
    _client(fake).list_comment_threads(channel_id="UCx")
    assert "pageToken" not in fake.thread_calls[0]
    assert fake.thread_calls[0]["moderationStatus"] == "published"


def test_list_comment_replies_params() -> None:
    fake = _FakeService({"items": []})
    _client(fake).list_comment_replies(parent_id="c1", page_token="R1")
    assert fake.reply_calls == [
        {
            "part": "snippet",
            "parentId": "c1",
            "textFormat": "plainText",
            "maxResults": 100,
            "pageToken": "R1",
        }
    ]
