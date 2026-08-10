from __future__ import annotations

import pytest

from tubekit.upstream.errors import (
    NotFound,
    OAuthExpiredError,
    UpstreamError,
    classify_http_status,
    is_retryable_status,
)
from tubekit.upstream.youtube_client import YouTubeClient


def test_401_403_oauth_map_to_oauth_expired() -> None:
    assert classify_http_status(401) is OAuthExpiredError
    assert classify_http_status(403) is OAuthExpiredError


def test_404_maps_to_not_found() -> None:
    assert classify_http_status(404) is NotFound


def test_500_maps_to_generic_upstream() -> None:
    assert classify_http_status(500) is UpstreamError


def test_retryable_statuses() -> None:
    assert is_retryable_status(500) is True
    assert is_retryable_status(503) is True
    assert is_retryable_status(429) is True
    assert is_retryable_status(404) is False
    assert is_retryable_status(401) is False


def test_upstream_error_carries_http_status_and_operation() -> None:
    err = UpstreamError(operation="youtube.videos.insert", http_status=500, message="boom")
    assert err.http_status == 500
    assert err.operation == "youtube.videos.insert"
    assert "boom" in str(err)


def test_not_found_defaults_http_status_404_and_carries_resource() -> None:
    err = NotFound(operation="youtube.videos.list", resource="video missing")
    assert err.http_status == 404
    assert err.resource == "video missing"


class _FakeExecutable:
    def __init__(self, *, result: object = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls = 0

    def execute(self) -> object:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


class _FakeVideos:
    def __init__(self, executable: object) -> None:
        self._executable = executable
        self.insert_kwargs: object = None
        self.list_kwargs: object = None
        self.update_kwargs: object = None

    def insert(self, **kwargs: object) -> object:
        self.insert_kwargs = kwargs
        return self._executable

    def list(self, **kwargs: object) -> object:
        self.list_kwargs = kwargs
        return self._executable

    def update(self, **kwargs: object) -> object:
        self.update_kwargs = kwargs
        return self._executable


class _FakeService:
    def __init__(self, videos: object) -> None:
        self._videos = videos

    def videos(self) -> object:
        return self._videos


def _make_http_error(status: int) -> Exception:
    from googleapiclient.errors import HttpError

    class _Resp:
        def __init__(self, s: int) -> None:
            self.status = s
            self.reason = "err"

    return HttpError(resp=_Resp(status), content=b'{"error":{"message":"x"}}')  # type: ignore[no-any-return]


def test_insert_video_returns_id_and_calls_once(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # No real media upload in tests: stub MediaFileUpload to a sentinel.
    monkeypatch.setattr("googleapiclient.http.MediaFileUpload", lambda *a, **k: object())
    executable = _FakeExecutable(result={"id": "vid123"})
    service = _FakeService(_FakeVideos(executable))
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: service)
    video_id = client.insert_video(
        snippet={"title": "t"}, status={"privacyStatus": "private"}, media_path="/tmp/v.mp4"
    )
    assert video_id == "vid123"
    assert executable.calls == 1


def test_insert_video_forwards_notify_subscribers(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # notify_subscribers must be threaded to videos().insert(notifySubscribers=...) (audit #7).
    monkeypatch.setattr("googleapiclient.http.MediaFileUpload", lambda *a, **k: object())
    videos = _FakeVideos(_FakeExecutable(result={"id": "vid"}))
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )
    client.insert_video(
        snippet={}, status={}, media_path="/tmp/v.mp4", notify_subscribers=True
    )
    assert isinstance(videos.insert_kwargs, dict)
    assert videos.insert_kwargs["notifySubscribers"] is True


def test_insert_video_never_retries_on_transient_status(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """videos.insert is NOT idempotent: a lost/5xx final response can follow a
    video that YouTube already created, and a fresh MediaFileUpload restarts the
    whole upload — a SECOND video on the channel plus another 1600 quota units,
    with only the second id ever audited. The transient failure must surface to
    the caller (who can check list_my_videos before re-calling); reads keep the
    retry (see test below).
    """
    monkeypatch.setattr("googleapiclient.http.MediaFileUpload", lambda *a, **k: object())
    calls = {"n": 0}

    class _Flaky:
        def execute(self) -> object:
            calls["n"] += 1
            raise _make_http_error(503)

    service = _FakeService(_FakeVideos(_Flaky()))
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: service)
    with pytest.raises(UpstreamError):
        client.insert_video(snippet={}, status={}, media_path="/tmp/v.mp4")
    assert calls["n"] == 1  # no second upload attempt


def test_insert_video_never_retries_on_transport_failure(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """The transport-level case (status None) is the classic duplicate: the final
    response of a completed multi-GB upload is lost to a dropped connection."""
    monkeypatch.setattr("googleapiclient.http.MediaFileUpload", lambda *a, **k: object())
    calls = {"n": 0}

    class _Dropped:
        def execute(self) -> object:
            calls["n"] += 1
            raise ConnectionError("connection dropped after final chunk")

    service = _FakeService(_FakeVideos(_Dropped()))
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: service)
    with pytest.raises(UpstreamError):
        client.insert_video(snippet={}, status={}, media_path="/tmp/v.mp4")
    assert calls["n"] == 1


def test_reads_still_retry_once_on_transient_status() -> None:
    # The retry machinery stays for idempotent calls — this is the regime the old
    # insert-retry test was really protecting.
    calls = {"n": 0}

    class _Flaky:
        def execute(self) -> object:
            calls["n"] += 1
            if calls["n"] == 1:
                raise _make_http_error(503)
            return {
                "items": [{
                    "status": {"uploadStatus": "uploaded", "privacyStatus": "private"},
                    "processingDetails": {"processingStatus": "processing"},
                }]
            }

    service = _FakeService(_FakeVideos(_Flaky()))
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: service)
    assert client.get_video_status(video_id="vid")["uploadStatus"] == "uploaded"
    assert calls["n"] == 2  # one retry only


def test_get_video_status_fetches_and_surfaces_processing_status() -> None:
    # H3: must request the processingDetails part and surface processingStatus (the
    # real processing phase), distinct from uploadStatus — not a copy of it.
    executable = _FakeExecutable(result={
        "items": [{
            "status": {"uploadStatus": "uploaded", "privacyStatus": "private"},
            "processingDetails": {"processingStatus": "processing"},
        }]
    })
    videos = _FakeVideos(executable)
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )
    status = client.get_video_status(video_id="vid")
    assert isinstance(videos.list_kwargs, dict)
    assert "processingDetails" in str(videos.list_kwargs["part"])
    assert status["uploadStatus"] == "uploaded"
    assert status["processingStatus"] == "processing"


def test_non_retryable_404_maps_to_not_found() -> None:
    from tubekit.upstream.errors import NotFound

    executable = _FakeExecutable(error=_make_http_error(404))
    service = _FakeService(_FakeVideos(executable))
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: service)
    with pytest.raises(NotFound):
        client.get_video_status(video_id="missing")
    assert executable.calls == 1  # 404 is not retried


class _FakeResource:
    """A discovery resource exposing .list(**kwargs) -> executable."""

    def __init__(self, executable: object) -> None:
        self._executable = executable
        self.list_kwargs: dict[str, object] | None = None

    def list(self, **kwargs: object) -> object:
        self.list_kwargs = kwargs
        return self._executable


class _MultiResourceService:
    """Service exposing channels()/playlistItems()/videos() for list_my_videos."""

    def __init__(
        self, *, channels: object, playlist_items: object, videos: object
    ) -> None:
        self._channels = channels
        self._playlist_items = playlist_items
        self._videos = videos

    def channels(self) -> object:
        return self._channels

    def playlistItems(self) -> object:
        return self._playlist_items

    def videos(self) -> object:
        return self._videos


def _uploads_service(
    *,
    uploads_id: str = "UUchannel",
    video_ids: list[str] | None = None,
    next_page_token: str | None = None,
    hydrated: list[dict[str, object]] | None = None,
) -> tuple[_MultiResourceService, _FakeResource, _FakeResource, _FakeResource]:
    video_ids = [] if video_ids is None else video_ids
    channels = _FakeResource(
        _FakeExecutable(
            result={
                "items": [
                    {"contentDetails": {"relatedPlaylists": {"uploads": uploads_id}}}
                ]
            }
        )
    )
    playlist_items = _FakeResource(
        _FakeExecutable(
            result={
                "items": [{"contentDetails": {"videoId": v}} for v in video_ids],
                "nextPageToken": next_page_token,
            }
        )
    )
    videos = _FakeResource(_FakeExecutable(result={"items": hydrated or []}))
    svc = _MultiResourceService(
        channels=channels, playlist_items=playlist_items, videos=videos
    )
    return svc, channels, playlist_items, videos


def test_list_videos_uses_uploads_playlist_and_hydrates_status() -> None:
    hydrated: list[dict[str, object]] = [
        {"id": "v1", "snippet": {"title": "A", "publishedAt": "2020"},
         "status": {"privacyStatus": "public"}},
        {"id": "v2", "snippet": {"title": "B", "publishedAt": "2021"},
         "status": {"privacyStatus": "private"}},
    ]
    svc, _channels, playlist_items, videos = _uploads_service(
        uploads_id="UUchan", video_ids=["v1", "v2"],
        next_page_token="tok2", hydrated=hydrated,
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    out = client.list_videos(page_size=2, page_token=None)

    assert out["nextPageToken"] == "tok2"
    assert [it["id"] for it in out["items"]] == ["v1", "v2"]
    assert out["items"][0]["status"]["privacyStatus"] == "public"
    # Regression: videos.list must NOT receive search-only params, and must
    # hydrate by id (the bug passed forMine/type to videos.list).
    assert videos.list_kwargs is not None
    assert "forMine" not in videos.list_kwargs
    assert "type" not in videos.list_kwargs
    assert videos.list_kwargs["id"] == "v1,v2"
    # The uploads playlist drives pagination.
    assert playlist_items.list_kwargs is not None
    assert playlist_items.list_kwargs["playlistId"] == "UUchan"
    assert playlist_items.list_kwargs["maxResults"] == 2


def test_list_videos_empty_uploads_skips_videos_call() -> None:
    svc, _channels, _playlist, videos = _uploads_service(video_ids=[], next_page_token=None)
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    out = client.list_videos(page_size=10, page_token=None)
    assert out["items"] == []
    # No video ids -> no wasted videos.list call.
    assert videos.list_kwargs is None


def test_403_maps_to_oauth_expired() -> None:
    from tubekit.upstream.errors import OAuthExpiredError

    # The first upstream call is channels.list; a 403 there maps to oauth-expired.
    error_channels = _FakeResource(_FakeExecutable(error=_make_http_error(403)))
    svc = _MultiResourceService(
        channels=error_channels,
        playlist_items=_FakeResource(_FakeExecutable(result={"items": []})),
        videos=_FakeResource(_FakeExecutable(result={"items": []})),
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    with pytest.raises(OAuthExpiredError):
        client.list_videos(page_size=5, page_token=None)


def test_list_videos_forwards_page_token_to_playlist() -> None:
    svc, _c, playlist_items, _v = _uploads_service(video_ids=[], next_page_token=None)
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    client.list_videos(page_size=25, page_token="PAGE2")
    assert playlist_items.list_kwargs is not None
    assert playlist_items.list_kwargs["pageToken"] == "PAGE2"


def test_list_videos_malformed_channels_response_returns_empty() -> None:
    # channels.list item without contentDetails must NOT raise a bare KeyError
    # (it would escape as an unstructured error past the service layer).
    channels = _FakeResource(_FakeExecutable(result={"items": [{}]}))
    svc = _MultiResourceService(
        channels=channels,
        playlist_items=_FakeResource(_FakeExecutable(result={"items": []})),
        videos=_FakeResource(_FakeExecutable(result={"items": []})),
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    out = client.list_videos(page_size=10, page_token=None)
    assert out == {"items": [], "nextPageToken": None}


def test_list_videos_caches_uploads_playlist_across_pages() -> None:
    # The uploads playlist id is stable for a channel/session: channels.list must
    # run once, not on every page.
    svc, channels, _p, _v = _uploads_service(video_ids=["v1"], next_page_token="t2")
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    client.list_videos(page_size=1, page_token=None)
    client.list_videos(page_size=1, page_token="t2")
    assert channels._executable.calls == 1  # type: ignore[attr-defined]


def test_list_videos_drops_videos_missing_from_hydration() -> None:
    # A deleted/private video still appears in the playlist page but is omitted by
    # videos.list; we surface only the hydrated ones, pagination unaffected.
    hydrated: list[dict[str, object]] = [
        {"id": "v1", "snippet": {"title": "A", "publishedAt": "2020"},
         "status": {"privacyStatus": "public"}},
    ]
    svc, _c, _p, _v = _uploads_service(
        video_ids=["v1", "v2", "v3"], next_page_token="nxt", hydrated=hydrated,
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    out = client.list_videos(page_size=3, page_token=None)
    assert [it["id"] for it in out["items"]] == ["v1"]
    assert out["nextPageToken"] == "nxt"


def test_youtube_client_forwards_client_creds_to_build_service() -> None:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    YouTubeClient(
        refresh_token="1//x",
        scopes=["s"],
        client_id="cid",
        client_secret="sec",
        build_service=fake_build,
    )
    assert captured["client_id"] == "cid"
    assert captured["client_secret"] == "sec"


def test_default_build_service_passes_client_creds_to_credentials(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import google.oauth2.credentials as gcreds
    import googleapiclient.discovery as disc

    from tubekit.upstream.youtube_client import _default_build_service

    captured: dict[str, object] = {}

    class _FakeCreds:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(gcreds, "Credentials", _FakeCreds)
    monkeypatch.setattr(disc, "build", lambda *a, **k: "service")
    svc = _default_build_service(
        refresh_token="1//x", scopes=["s"], client_id="cid", client_secret="sec"
    )
    assert svc == "service"
    assert captured["client_id"] == "cid"
    assert captured["client_secret"] == "sec"


def test_get_channel_statistics_returns_lifetime_snapshot() -> None:
    # channels().list is exercised via the same _FakeResource/_MultiResourceService
    # fakes used by the list_videos tests above.
    channels = _FakeResource(
        _FakeExecutable(
            result={
                "items": [
                    {
                        "snippet": {"title": "Alpha Channel"},
                        "statistics": {
                            "subscriberCount": "1520",
                            "viewCount": "204000",
                            "videoCount": "48",
                        },
                    }
                ]
            }
        )
    )
    svc = _MultiResourceService(
        channels=channels,
        playlist_items=_FakeResource(_FakeExecutable(result={"items": []})),
        videos=_FakeResource(_FakeExecutable(result={"items": []})),
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    out = client.get_channel_statistics()
    assert out == {
        "title": "Alpha Channel",
        "subscriber_count": 1520,
        "view_count": 204000,
        "video_count": 48,
    }


def test_get_channel_statistics_requests_stats_snippet_and_mine() -> None:
    # channels.list must request part="statistics,snippet" with mine=True.
    channels = _FakeResource(
        _FakeExecutable(
            result={
                "items": [
                    {
                        "snippet": {"title": "S"},
                        "statistics": {
                            "subscriberCount": "10", "viewCount": "20", "videoCount": "3"
                        },
                    }
                ]
            }
        )
    )
    svc = _MultiResourceService(
        channels=channels,
        playlist_items=_FakeResource(_FakeExecutable(result={"items": []})),
        videos=_FakeResource(_FakeExecutable(result={"items": []})),
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    client.get_channel_statistics()
    assert channels.list_kwargs is not None
    assert channels.list_kwargs["part"] == "statistics,snippet"
    assert channels.list_kwargs["mine"] is True


def test_get_channel_statistics_raises_not_found_when_no_items() -> None:
    # NotFound mirror of the happy get_channel_statistics test (empty items list).
    channels = _FakeResource(_FakeExecutable(result={"items": []}))
    svc = _MultiResourceService(
        channels=channels,
        playlist_items=_FakeResource(_FakeExecutable(result={"items": []})),
        videos=_FakeResource(_FakeExecutable(result={"items": []})),
    )
    client = YouTubeClient(refresh_token="1//x", scopes=["s"], build_service=lambda **_: svc)
    with pytest.raises(NotFound):
        client.get_channel_statistics()


def test_get_video_details_returns_all_parts_and_requests_them() -> None:
    # Happy mirror of the NotFound test below: asserts the requested part= and the
    # four sub-dicts surfaced from a present item.
    videos = _FakeVideos(
        _FakeExecutable(
            result={
                "items": [
                    {
                        "snippet": {"title": "Video Title", "publishedAt": "2026-05-15T08:00:00Z"},
                        "statistics": {"viewCount": "5000"},
                        "contentDetails": {"duration": "PT1H0M3S"},
                        "status": {"privacyStatus": "public"},
                    }
                ]
            }
        )
    )
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )
    out = client.get_video_details(video_id="vid1")
    assert out["snippet"]["title"] == "Video Title"
    assert out["statistics"]["viewCount"] == "5000"
    assert out["contentDetails"]["duration"] == "PT1H0M3S"
    assert out["status"]["privacyStatus"] == "public"
    assert isinstance(videos.list_kwargs, dict)
    assert videos.list_kwargs["part"] == "snippet,statistics,contentDetails,status"
    assert videos.list_kwargs["id"] == "vid1"


def test_get_video_details_raises_not_found_for_missing_video() -> None:
    # videos().list is exercised via the same _FakeVideos/_FakeService fakes used
    # by the insert_video/get_video_status tests above.
    videos = _FakeVideos(_FakeExecutable(result={"items": []}))
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )
    with pytest.raises(NotFound):
        client.get_video_details(video_id="ghost")


def test_get_video_titles_batches_one_videos_list_call() -> None:
    # Resolves arbitrary ids (e.g. the analytics top-video ids) in ONE batched
    # videos.list(id="a,b,...") — NOT by paging the uploads playlist, which only
    # covers recent uploads. Missing/deleted ids are simply absent from the map.
    videos = _FakeVideos(
        _FakeExecutable(
            result={
                "items": [
                    {"id": "v1", "snippet": {"title": "Old Loop"}},
                    {"id": "v2", "snippet": {"title": "Ocean Waves"}},
                ]
            }
        )
    )
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )
    out = client.get_video_titles(video_ids=["v1", "v2", "ghost"])
    assert out == {"v1": "Old Loop", "v2": "Ocean Waves"}
    assert isinstance(videos.list_kwargs, dict)
    assert videos.list_kwargs["part"] == "snippet"
    assert videos.list_kwargs["id"] == "v1,v2,ghost"


def test_get_video_titles_empty_ids_skips_upstream_call() -> None:
    videos = _FakeVideos(_FakeExecutable(result={"items": []}))
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )
    assert client.get_video_titles(video_ids=[]) == {}
    # No ids -> no wasted videos.list call.
    assert videos.list_kwargs is None


def test_a_local_build_error_is_not_retried_as_a_transport_failure() -> None:
    """Building the request is our code; only executing it talks to Google.

    Both lived inside the same `try`, so a TypeError from a bad keyword — a bug
    in this repo — was read as a transport-level failure, retried once (building
    it a second time, with whatever side effects that has) and finally reported
    as `UpstreamError` 503. A local mistake dressed up as Google being down is
    the hardest kind of bug to chase.
    """
    executable = _FakeExecutable(result={"ok": True})
    builds = 0

    def _factory() -> object:
        nonlocal builds
        builds += 1
        raise TypeError("list() got an unexpected keyword argument 'maxResult'")

    client = YouTubeClient.__new__(YouTubeClient)
    with pytest.raises(TypeError):
        client._call("videos.list", _factory)

    assert builds == 1, "a local build error must not be retried"
    assert executable.calls == 0


def test_update_video_sends_only_the_parts_it_was_given() -> None:
    """`part` must list exactly the parts in the body — no more.

    `videos.update` REPLACES every part it receives, so naming a part while
    sending it empty blanks it upstream. That is precisely the bug PR #56/#57
    fixed for playlists; this client had the same shape and no test at all, on
    the resource where the damage is worst (title and description of a video).
    """
    executable = _FakeExecutable(result={"id": "vid1"})
    videos = _FakeVideos(executable)
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )

    client.update_video(video_id="vid1", snippet={"title": "T"}, status={})

    kwargs = videos.update_kwargs
    assert isinstance(kwargs, dict)
    assert kwargs["part"] == "snippet"
    assert "status" not in kwargs["body"]
    assert kwargs["body"]["snippet"] == {"title": "T"}
    assert kwargs["body"]["id"] == "vid1"


def test_update_video_status_only_does_not_name_the_snippet_part() -> None:
    executable = _FakeExecutable(result={"id": "vid1"})
    videos = _FakeVideos(executable)
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )

    client.update_video(video_id="vid1", snippet={}, status={"privacyStatus": "private"})

    kwargs = videos.update_kwargs
    assert isinstance(kwargs, dict)
    assert kwargs["part"] == "status"
    assert "snippet" not in kwargs["body"]


def test_update_video_with_both_parts_names_both_in_order() -> None:
    executable = _FakeExecutable(result={"id": "vid1"})
    videos = _FakeVideos(executable)
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )

    client.update_video(
        video_id="vid1", snippet={"title": "T"}, status={"privacyStatus": "public"}
    )

    assert isinstance(videos.update_kwargs, dict)
    assert videos.update_kwargs["part"] == "snippet,status"


def test_get_video_snippet_of_a_missing_video_is_not_found() -> None:
    executable = _FakeExecutable(result={"items": []})
    videos = _FakeVideos(executable)
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )

    with pytest.raises(NotFound):
        client.get_video_snippet(video_id="ghost")


def test_get_video_snippet_asks_for_snippet_and_status() -> None:
    executable = _FakeExecutable(
        result={"items": [{"snippet": {"title": "T"}, "status": {"privacyStatus": "public"}}]}
    )
    videos = _FakeVideos(executable)
    client = YouTubeClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _FakeService(videos)
    )

    out = client.get_video_snippet(video_id="vid1")

    assert isinstance(videos.list_kwargs, dict)
    assert videos.list_kwargs["part"] == "snippet,status"
    assert out == {"snippet": {"title": "T"}, "status": {"privacyStatus": "public"}}
