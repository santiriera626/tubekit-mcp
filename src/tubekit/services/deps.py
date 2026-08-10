"""ServiceDeps — the dependency bundle for the pure services (Plan 00 Seam 9).

Plan 05's tools call ``ctx.deps.<service>.run_*(...)``. There is NO audit/quota/
idempotency object here: those are module-level functions (Seams 1/3/6) invoked
directly with ``deps.engine``. The ``analytics`` field is the upstream Analytics
client; the analytics *service* module is ``analytics_service`` (name-clash
resolution). ``compliance_registry`` is the ``tubekit.compliance.registry``
module (carries ``evaluate``).

The service-module fields are typed with structural ``Protocol``\\s (one per
``run_*`` entry point) rather than bare ``ModuleType``, so ``mypy --strict`` can
verify the ``ctx.deps.<service>.run_*`` dispatch — a module satisfies its Protocol
structurally. Likewise ``credentials_for`` returns a ``Credentials`` Protocol and
``compliance_registry`` is a ``CompliancePort`` (audit finding #14, 2026-06-15).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from sqlalchemy.engine import Engine

if TYPE_CHECKING:  # avoid importing FastMCP-free heavy deps at module import (D10-safe)
    from datetime import datetime

    from tubekit.channels.registry import ChannelRegistry
    from tubekit.models.cfg import TokenScope
    from tubekit.models.compliance import ComplianceReport
    from tubekit.models.envelope import ToolResult
    from tubekit.models.video import VideoMetadata, VideoMetadataPatch
    from tubekit.oauth.store import TokenStore
    from tubekit.upstream.analytics_client import AnalyticsClient
    from tubekit.upstream.youtube_client import YouTubeClient


class Credentials(Protocol):
    """Live OAuth credentials returned by ``credentials_for`` (google-auth shaped).

    Structural — only the fields tubekit reads. ``expiry`` is the access-token
    expiry (a naive-UTC ``datetime`` per google-auth) that the check_oauth probe
    surfaces; ``token`` is the freshly minted access token.
    """

    token: str | None
    expiry: datetime | None


class CompliancePort(Protocol):
    """The compliance rule registry as the services consume it (ADR D4)."""

    def evaluate(self, meta: VideoMetadata, *, thumbnail_present: bool) -> ComplianceReport: ...


class UploadService(Protocol):
    def run_upload(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        video_path: str,
        metadata: VideoMetadata,
        idempotency_key: str,
        privacy_status: str = ...,
        notify_subscribers: bool = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class ComplianceService(Protocol):
    def run_validation(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        metadata: VideoMetadata,
        thumbnail_present: bool,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class ThumbnailService(Protocol):
    def run_set_thumbnail(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        video_id: str,
        thumbnail_path: str,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class MetadataService(Protocol):
    def run_update_metadata(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        video_id: str,
        patch: VideoMetadataPatch,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class StatusService(Protocol):
    def run_get_video_status(
        self, *, deps: ServiceDeps, channel: str, video_id: str, actor: tuple[str, str]
    ) -> ToolResult: ...


class AnalyticsService(Protocol):
    def run_get_analytics(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        metrics: list[str],
        dimensions: list[str],
        start_date: str,
        end_date: str,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class ListingService(Protocol):
    def run_list_my_videos(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        page_size: int = ...,
        page_token: str | None = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class IngestService(Protocol):
    def run_request_ingest_upload(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        filename: str,
        size_bytes: int,
        sha256: str,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class PreflightService(Protocol):
    def run_check_oauth(
        self, *, deps: ServiceDeps, channel: str, actor: tuple[str, str]
    ) -> ToolResult: ...


class ChannelReportService(Protocol):
    def run_get_channel_report(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        period: str = "28d",
        start_date: str | None = None,
        end_date: str | None = None,
        granularity: str = "auto",
        actor: tuple[str, str],
    ) -> ToolResult: ...


class VideoReportService(Protocol):
    def run_get_video_report(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        video_id: str,
        period: str = "lifetime",
        start_date: str | None = None,
        end_date: str | None = None,
        granularity: str = "auto",
        actor: tuple[str, str],
    ) -> ToolResult: ...


class PortfolioReportService(Protocol):
    def run_get_portfolio_report(
        self,
        *,
        deps: ServiceDeps,
        channels: list[str] | None = None,
        period: str = "28d",
        start_date: str | None = None,
        end_date: str | None = None,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class CommentsService(Protocol):
    def run_get_comments_digest(
        self,
        *,
        deps: ServiceDeps,
        channels: list[str] | None = ...,
        force_sync: bool = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_list_comments(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        video_id: str | None = ...,
        only: str = ...,
        search: str | None = ...,
        order: str = ...,
        page_size: int = ...,
        page: int = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_get_comment_thread(
        self, *, deps: ServiceDeps, channel: str, comment_id: str, actor: tuple[str, str]
    ) -> ToolResult: ...

    def run_mark_comments_reviewed(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        ids: list[str] | None = ...,
        video_id: str | None = ...,
        all_unread: bool = ...,
        state: str = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...


class PlaylistsService(Protocol):
    def run_list_playlists(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        page_size: int = ...,
        page_token: str | None = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_list_playlist_items(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        playlist_id: str,
        page_size: int = ...,
        page_token: str | None = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_create_playlist(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        title: str,
        description: str = ...,
        privacy_status: str = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_update_playlist(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        playlist_id: str,
        title: str | None = ...,
        description: str | None = ...,
        privacy_status: str | None = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_add_to_playlist(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        playlist_id: str,
        video_id: str,
        position: int | None = ...,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_remove_from_playlist(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        playlist_item_id: str,
        actor: tuple[str, str],
    ) -> ToolResult: ...

    def run_reorder_playlist_item(
        self,
        *,
        deps: ServiceDeps,
        channel: str,
        playlist_id: str,
        playlist_item_id: str,
        video_id: str,
        position: int,
        actor: tuple[str, str],
    ) -> ToolResult: ...


@dataclass(frozen=True)
class IngestUploadConfig:
    """Brokered-ingest settings the request_ingest_upload service needs.

    ``url_base`` is the public origin clients reach the server at; the one-time
    upload URL is ``{url_base}/ingest/{token}``. ``None`` on ``ServiceDeps``
    means this deployment does not broker uploads (precondition_failed).

    ``max_pending`` caps how many pending-and-unexpired uploads may exist at once
    (audit #4): each one authorizes a PUT that can stage up to ``max_bytes`` on
    disk, so an unbounded count is a disk-exhaustion DoS.
    """

    url_base: str
    ttl_seconds: int
    max_bytes: int
    max_pending: int = 32


@dataclass
class ServiceDeps:
    engine: Engine
    registry: ChannelRegistry
    token_store: TokenStore
    # Per-channel upstream-client providers (Seam 9): given a channel alias they
    # return a client bound to *that* channel's stored credential. NEVER a single
    # global client — that would route every channel's calls to one token.
    youtube_for: Callable[[str], YouTubeClient]
    analytics_for: Callable[[str], AnalyticsClient]
    # Per-channel OAuth-credentials provider (Seam 11): refreshes that channel's
    # stored grant against Google's token endpoint and returns live credentials
    # (carrying `.token` + `.expiry`), or raises ChannelOAuthExpired. Used by the
    # check_oauth pre-flight for a zero-quota liveness probe — it never reaches
    # the Data API. Distinct from youtube_for/analytics_for, which wrap a *Data*
    # client around the same refreshed grant.
    credentials_for: Callable[[str], Credentials]
    compliance_registry: CompliancePort
    actor: tuple[str, str]  # (actor_type, actor_id)
    # Service modules exposed for ctx.deps.<name>.run_*(...). Each is typed by the
    # structural Protocol for its single run_* entry point (audit #14).
    upload: UploadService
    compliance: ComplianceService
    thumbnail: ThumbnailService
    metadata: MetadataService
    status: StatusService
    analytics_service: AnalyticsService
    listing: ListingService
    ingest: IngestService
    preflight: PreflightService
    channel_report: ChannelReportService
    video_report: VideoReportService
    portfolio_report: PortfolioReportService
    comments: CommentsService
    playlists: PlaylistsService
    # Server-side media ingest directory (Settings.ingest_dir). The server only
    # reads its own filesystem: clients transfer media here first, then pass
    # `<ingest_dir>/<file>` as video_path. None when no ingest mount exists.
    ingest_dir: str | None = None
    # Brokered-ingest configuration (request_ingest_upload). None disables the
    # tool with precondition_failed; requires ingest_dir to also be set.
    ingest_upload: IngestUploadConfig | None = None
    # Delete the source file from ingest_dir once the upstream call is confirmed
    # (Settings.ingest_purge_after_upload). No effect without
    # ingest_dir: only files inside that directory are the server's to reclaim.
    ingest_purge_after_upload: bool = True
    # The calling HTTP token's channel scope. On the shared composition-root
    # instance this stays None; run_tool hands each delegate a per-request
    # `dataclasses.replace` snapshot carrying the caller's scope + actor
    # (the old shared-deps stamping raced between concurrent
    # requests). None = unscoped caller (stdio, or no HTTP principal): the
    # portfolio service then enumerates ALL registered channels.
    token_scope: TokenScope | None = None
