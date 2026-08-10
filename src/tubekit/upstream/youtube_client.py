"""YouTube Data API v3 wrapper (ADR D9).

Every method funnels through ``_call`` which wraps the upstream request in
exactly ONE manual ``youtube.<operation>`` span (shape attributes only — never
payloads), retries exactly once on a transient status, and maps HTTP errors to
the upstream taxonomy. No auto-instrumentation is ever enabled.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from opentelemetry import trace

from tubekit.upstream._client_base import build_google_service, call_with_retry
from tubekit.upstream.errors import NotFound

_tracer = trace.get_tracer("tubekit.upstream.youtube")


def _default_build_service(
    *,
    refresh_token: str,
    scopes: list[str],
    client_id: str | None = None,
    client_secret: str | None = None,
) -> Any:
    """Build a real googleapiclient Resource from a refresh token.

    Kept as a module-level name (and re-tested per client) because the tests
    monkeypatch it here; the lazy Google imports live in ``_client_base``.

    ``client_id``/``client_secret`` are required for a confidential (Desktop/Web)
    client: google-auth refuses to refresh the access token client-side without
    them, so every call would fail with OAUTH_CHANNEL_EXPIRED.
    """
    return build_google_service(
        service="youtube",
        version="v3",
        refresh_token=refresh_token,
        scopes=scopes,
        client_id=client_id,
        client_secret=client_secret,
    )


class YouTubeClient:
    def __init__(
        self,
        *,
        refresh_token: str,
        scopes: list[str],
        client_id: str | None = None,
        client_secret: str | None = None,
        build_service: Callable[..., Any] = _default_build_service,
    ) -> None:
        self._service = build_service(
            refresh_token=refresh_token,
            scopes=scopes,
            client_id=client_id,
            client_secret=client_secret,
        )
        # The uploads-playlist id is immutable for this channel; resolved lazily
        # by list_videos and cached so channels.list runs once, not per page.
        self._uploads_playlist_id: str | None = None

    def _call(
        self,
        operation: str,
        request_factory: Callable[[], Any],
        *,
        allow_retry: bool = True,
    ) -> Any:
        return call_with_retry(
            tracer=_tracer, api="youtube", operation=operation,
            request_factory=request_factory, allow_retry=allow_retry,
        )

    def insert_video(
        self,
        *,
        snippet: dict[str, Any],
        status: dict[str, Any],
        media_path: str,
        notify_subscribers: bool = False,
    ) -> str:
        from googleapiclient.http import MediaFileUpload

        def factory() -> Any:
            media = MediaFileUpload(media_path, resumable=True)
            return self._service.videos().insert(
                part="snippet,status",
                notifySubscribers=notify_subscribers,
                body={"snippet": snippet, "status": status},
                media_body=media,
            )

        # Never auto-retried: not idempotent (see call_with_retry's docstring —
        # a retry after a lost final response uploads a SECOND video).
        result = self._call("videos.insert", factory, allow_retry=False)
        return str(result["id"])

    def set_thumbnail(self, *, video_id: str, thumbnail_path: str) -> None:
        from googleapiclient.http import MediaFileUpload

        def factory() -> Any:
            media = MediaFileUpload(thumbnail_path)
            return self._service.thumbnails().set(videoId=video_id, media_body=media)

        self._call("thumbnails.set", factory)

    def update_video(
        self, *, video_id: str, snippet: dict[str, Any], status: dict[str, Any]
    ) -> dict[str, Any]:
        def factory() -> Any:
            body: dict[str, Any] = {"id": video_id}
            if snippet:
                body["snippet"] = snippet
            if status:
                body["status"] = status
            parts = ",".join(
                p for p, present in (("snippet", snippet), ("status", status)) if present
            )
            return self._service.videos().update(part=parts, body=body)

        return dict(self._call("videos.update", factory))

    def get_video_status(self, *, video_id: str) -> dict[str, Any]:
        def factory() -> Any:
            # processingDetails carries the genuine processing phase
            # (processingStatus: processing/succeeded/failed/terminated), which is
            # distinct from status.uploadStatus (uploaded/processed/...). Both are
            # surfaced so the service can report them independently (H3).
            return self._service.videos().list(
                part="status,processingDetails", id=video_id
            )

        result = self._call("videos.list", factory)
        items = result.get("items", [])
        if not items:
            raise NotFound(operation="youtube.videos.list", resource=f"video {video_id}")
        item = items[0]
        status = dict(item["status"])
        processing = item.get("processingDetails") or {}
        status["processingStatus"] = processing.get("processingStatus", "")
        return status

    def get_video_snippet(self, *, video_id: str) -> dict[str, Any]:
        def factory() -> Any:
            return self._service.videos().list(part="snippet,status", id=video_id)

        result = self._call("videos.list", factory)
        items = result.get("items", [])
        if not items:
            raise NotFound(operation="youtube.videos.list", resource=f"video {video_id}")
        return {"snippet": dict(items[0]["snippet"]), "status": dict(items[0]["status"])}

    def get_channel_statistics(self) -> dict[str, Any]:
        """Lifetime snapshot of the authenticated channel (1 Data-v3 unit)."""

        def factory() -> Any:
            return self._service.channels().list(part="statistics,snippet", mine=True)

        result = self._call("channels.list", factory)
        items = result.get("items", [])
        if not items:
            raise NotFound(operation="youtube.channels.list", resource="own channel")
        item = items[0]
        stats = item.get("statistics", {})
        return {
            "title": item.get("snippet", {}).get("title", ""),
            "subscriber_count": int(stats.get("subscriberCount", 0)),
            "view_count": int(stats.get("viewCount", 0)),
            "video_count": int(stats.get("videoCount", 0)),
        }

    def get_video_details(self, *, video_id: str) -> dict[str, Any]:
        """Full metadata + lifetime counters for one video (1 Data-v3 unit)."""

        def factory() -> Any:
            return self._service.videos().list(
                part="snippet,statistics,contentDetails,status", id=video_id
            )

        result = self._call("videos.list", factory)
        items = result.get("items", [])
        if not items:
            raise NotFound(operation="youtube.videos.list", resource=f"video {video_id}")
        item = items[0]
        return {
            "snippet": dict(item.get("snippet", {})),
            "statistics": dict(item.get("statistics", {})),
            "contentDetails": dict(item.get("contentDetails", {})),
            "status": dict(item.get("status", {})),
        }

    def get_video_titles(self, *, video_ids: list[str]) -> dict[str, str]:
        """Resolve arbitrary video ids to titles in ONE batched call (1 unit).

        Unlike paging the uploads playlist, this reaches ANY id (e.g. the
        analytics top-video ids, which are rarely the most recent uploads).
        Missing/deleted ids are simply absent from the returned map; an empty
        input skips the upstream call entirely.
        """
        if not video_ids:
            return {}

        def factory() -> Any:
            return self._service.videos().list(part="snippet", id=",".join(video_ids))

        result = self._call("videos.list", factory)
        return {
            str(item.get("id", "")): str(item.get("snippet", {}).get("title", ""))
            for item in result.get("items", [])
        }

    def _resolve_uploads_playlist(self) -> str | None:
        """Return the authenticated channel's uploads-playlist id, or ``None``.

        Cached for the client's lifetime: one ``YouTubeClient`` is bound to one
        channel's OAuth session and the uploads playlist id is immutable, so
        ``channels.list`` runs once rather than on every page. Missing fields
        (brand-new channel, unexpected shape) yield ``None`` instead of a bare
        ``KeyError`` escaping the upstream-error taxonomy.
        """
        if self._uploads_playlist_id is not None:
            return self._uploads_playlist_id

        def channels_factory() -> Any:
            return self._service.channels().list(part="contentDetails", mine=True)

        channels = self._call("channels.list", channels_factory)
        channel_items = channels.get("items", [])
        if not channel_items:
            return None
        related = channel_items[0].get("contentDetails", {}).get("relatedPlaylists", {})
        uploads = related.get("uploads")
        if not uploads:
            return None
        self._uploads_playlist_id = str(uploads)
        return self._uploads_playlist_id

    def list_videos(self, *, page_size: int, page_token: str | None) -> dict[str, Any]:
        """List the authenticated channel's own videos.

        ``forMine``/``type`` are ``search.list`` parameters and are rejected by
        ``videos.list`` (client-side ``TypeError``). The correct, low-quota path
        is: resolve the channel's *uploads* playlist, page it, then hydrate the
        page with ``videos.list`` so each item still carries ``snippet``+``status``
        (which ``search.list`` would not return).
        """
        uploads_playlist = self._resolve_uploads_playlist()
        if uploads_playlist is None:
            return {"items": [], "nextPageToken": None}

        def playlist_factory() -> Any:
            return self._service.playlistItems().list(
                part="contentDetails",
                playlistId=uploads_playlist,
                maxResults=page_size,
                pageToken=page_token,
            )

        page = self._call("playlistItems.list", playlist_factory)
        next_page_token = page.get("nextPageToken")
        video_ids = [
            it["contentDetails"]["videoId"] for it in page.get("items", [])
        ]
        if not video_ids:
            return {"items": [], "nextPageToken": next_page_token}

        def videos_factory() -> Any:
            return self._service.videos().list(
                part="snippet,status", id=",".join(video_ids)
            )

        videos = self._call("videos.list", videos_factory)
        return {"items": videos.get("items", []), "nextPageToken": next_page_token}

    # ----------------------------------------------------------------- #
    # Playlists (playlists.* + playlistItems.*)
    #
    # Every method returns the RAW upstream page/resource; shaping into the
    # tool envelope is the service's job, same split as list_videos above.
    # ----------------------------------------------------------------- #

    def list_playlists(
        self, *, page_size: int = 50, page_token: str | None = None
    ) -> dict[str, Any]:
        """Page the authenticated channel's own playlists.

        ``mine=True`` is what scopes the query to this OAuth grant; without it
        ``playlists.list`` demands an explicit ``id`` or ``channelId``.
        ``contentDetails`` carries ``itemCount``, which is the one field that
        makes a listing useful without a second call per list.
        """

        def factory() -> Any:
            return self._service.playlists().list(
                part="snippet,status,contentDetails",
                mine=True,
                maxResults=page_size,
                pageToken=page_token,
            )

        return dict(self._call("playlists.list", factory))

    def create_playlist(
        self, *, title: str, description: str = "", privacy_status: str = "private"
    ) -> dict[str, Any]:
        """Create a playlist and return the created resource (carrying ``id``)."""

        def factory() -> Any:
            return self._service.playlists().insert(
                part="snippet,status",
                body={
                    "snippet": {"title": title, "description": description},
                    "status": {"privacyStatus": privacy_status},
                },
            )

        return dict(self._call("playlists.insert", factory))

    def get_playlist(self, *, playlist_id: str) -> dict[str, Any]:
        """Read ONE playlist resource, for the read-merge-write of an update.

        A missing id is not a 404 upstream: ``playlists.list`` answers HTTP 200
        with an empty ``items``. Mapping that to ``NotFound`` here keeps the
        caller from indexing ``items[0]`` and surfacing an IndexError as an
        internal error instead of a clean not_found envelope.
        """

        def factory() -> Any:
            return self._service.playlists().list(part="snippet,status", id=playlist_id)

        page = self._call("playlists.list", factory)
        items = page.get("items") or []
        if not items:
            raise NotFound(
                operation="youtube.playlists.list", resource=f"playlist {playlist_id}"
            )
        return dict(items[0])

    def update_playlist(
        self, *, playlist_id: str, title: str, description: str, privacy_status: str
    ) -> dict[str, Any]:
        """Overwrite a playlist's snippet+status.

        Every field is required because this REPLACES both parts — the caller is
        responsible for having merged the unchanged values in first (that is what
        ``services.playlists.run_update_playlist`` does with ``get_playlist``).
        Omitting ``description`` here would blank it upstream.
        """

        def factory() -> Any:
            return self._service.playlists().update(
                part="snippet,status",
                body={
                    "id": playlist_id,
                    "snippet": {"title": title, "description": description},
                    "status": {"privacyStatus": privacy_status},
                },
            )

        return dict(self._call("playlists.update", factory))

    def list_playlist_items(
        self, *, playlist_id: str, page_size: int = 50, page_token: str | None = None
    ) -> dict[str, Any]:
        """Page one playlist's items.

        ``status`` is requested because a playlist happily holds a video that has
        since gone private or was deleted; without it a stale entry is invisible
        and the list looks healthier than it is.
        """

        def factory() -> Any:
            return self._service.playlistItems().list(
                part="snippet,status",
                playlistId=playlist_id,
                maxResults=page_size,
                pageToken=page_token,
            )

        return dict(self._call("playlistItems.list", factory))

    def add_playlist_item(
        self, *, playlist_id: str, video_id: str, position: int | None = None
    ) -> dict[str, Any]:
        """Append (or insert at ``position``) a video into a playlist.

        ``position`` is OMITTED rather than sent as null when unset: YouTube
        rejects an explicit null, and an absent key means "append at the end".
        """
        snippet: dict[str, Any] = {
            "playlistId": playlist_id,
            "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }
        if position is not None:
            snippet["position"] = position

        def factory() -> Any:
            return self._service.playlistItems().insert(
                part="snippet", body={"snippet": snippet}
            )

        return dict(self._call("playlistItems.insert", factory))

    def move_playlist_item(
        self, *, playlist_item_id: str, playlist_id: str, video_id: str, position: int
    ) -> dict[str, Any]:
        """Move an existing item to ``position`` within its playlist.

        ``playlistItems.update`` REPLACES the whole ``snippet`` part, so the
        request has to carry ``playlistId`` and ``resourceId`` again even though
        neither is changing — sending only ``id``+``position`` drops them from
        the resource and Google answers 400. Same replace-not-merge trap as
        ``videos.update`` in the metadata service.
        """

        def factory() -> Any:
            return self._service.playlistItems().update(
                part="snippet",
                body={
                    "id": playlist_item_id,
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id},
                        "position": position,
                    },
                },
            )

        return dict(self._call("playlistItems.update", factory))

    def remove_playlist_item(self, *, playlist_item_id: str) -> None:
        """Delete one playlist item.

        Keyed by the ITEM id, not the video id: the same video may sit in a
        playlist more than once, so YouTube has no way to disambiguate from the
        video alone. Callers get the item id from ``list_playlist_items``.
        """

        def factory() -> Any:
            return self._service.playlistItems().delete(id=playlist_item_id)

        self._call("playlistItems.delete", factory)

    def list_comment_threads(
        self,
        *,
        channel_id: str,
        moderation_status: str = "published",
        page_token: str | None = None,
        max_results: int = 100,
    ) -> dict[str, Any]:
        """One raw commentThreads.list page for the whole channel (1 unit).

        ``order=time`` + ``textFormat=plainText`` are fixed by the sync engine's
        contract (spec §6); ``moderationStatus`` selects the pass.
        """
        params: dict[str, Any] = {
            "part": "snippet,replies",
            "allThreadsRelatedToChannelId": channel_id,
            "moderationStatus": moderation_status,
            "order": "time",
            "textFormat": "plainText",
            "maxResults": max_results,
        }
        if page_token is not None:
            params["pageToken"] = page_token

        def factory() -> Any:
            return self._service.commentThreads().list(**params)

        return dict(self._call("commentThreads.list", factory))

    def list_comment_replies(
        self,
        *,
        parent_id: str,
        page_token: str | None = None,
        max_results: int = 100,
    ) -> dict[str, Any]:
        """One raw comments.list page of a thread's replies (1 unit)."""
        params: dict[str, Any] = {
            "part": "snippet",
            "parentId": parent_id,
            "textFormat": "plainText",
            "maxResults": max_results,
        }
        if page_token is not None:
            params["pageToken"] = page_token

        def factory() -> Any:
            return self._service.comments().list(**params)

        return dict(self._call("comments.list", factory))
