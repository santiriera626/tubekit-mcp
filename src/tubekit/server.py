"""Composition root (ADR §4, D9, D10).

`build_app` is the single place where settings, telemetry, the SQLite engine,
the channel registry, the stores, and the pure services are constructed and
wired into one `AppContext`, then handed to each tool's `register(...)`. Both
transports call `build_app`; only the run() invocation differs.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP

if TYPE_CHECKING:
    from tubekit.transport.auth_middleware import TokenAuthenticator

from tubekit import __version__
from tubekit.channels.registry import ChannelRegistry
from tubekit.compliance import registry as compliance_registry
from tubekit.config import Settings
from tubekit.db import make_engine
from tubekit.models.cfg import TokenScope
from tubekit.oauth import build_token_store
from tubekit.oauth.credentials import build_credentials, load_client_secret
from tubekit.oauth.store import TokenStore
from tubekit.ratelimit.buckets import bucket_for
from tubekit.services import (
    analytics as analytics_service,
)
from tubekit.services import (
    channel_report as channel_report_service,
)
from tubekit.services import (
    comments as comments_service,
)
from tubekit.services import (
    compliance as compliance_service,
)
from tubekit.services import (
    ingest as ingest_service,
)
from tubekit.services import (
    listing as listing_service,
)
from tubekit.services import (
    metadata as metadata_service,
)
from tubekit.services import (
    playlists as playlists_service,
)
from tubekit.services import (
    portfolio_report as portfolio_report_service,
)
from tubekit.services import (
    preflight as preflight_service,
)
from tubekit.services import (
    status as status_service,
)
from tubekit.services import (
    thumbnail as thumbnail_service,
)
from tubekit.services import (
    upload as upload_service,
)
from tubekit.services import (
    video_report as video_report_service,
)
from tubekit.services.deps import IngestUploadConfig, ServiceDeps
from tubekit.telemetry.log_config import configure_logging
from tubekit.telemetry.metrics import configure_metrics
from tubekit.telemetry.setup import configure_tracing
from tubekit.tools import (
    add_to_playlist,
    check_oauth,
    create_playlist,
    get_analytics,
    get_channel_report,
    get_portfolio_report,
    get_video_report,
    get_video_status,
    list_my_videos,
    list_playlist_items,
    list_playlists,
    remove_from_playlist,
    reorder_playlist_item,
    request_ingest_upload,
    set_thumbnail,
    update_metadata,
    update_playlist,
    upload_video,
    validate_compliance,
)
from tubekit.tools import (
    get_comment_thread as get_comment_thread_tool,
)
from tubekit.tools import (
    get_comments_digest as get_comments_digest_tool,
)
from tubekit.tools import (
    list_comments as list_comments_tool,
)
from tubekit.tools import (
    mark_comments_reviewed as mark_comments_reviewed_tool,
)
from tubekit.tools._context import AppContext
from tubekit.transport.request_principal import current_request_principal
from tubekit.upstream.analytics_client import AnalyticsClient
from tubekit.upstream.youtube_client import YouTubeClient

# Documented default registry location (ADR §4 file tree: real configs live in
# ``~/.config/tubekit/channels/``). Used when no explicit ``channels_path`` is
# supplied so ``ChannelRegistry.load`` never receives ``None``.
DEFAULT_CHANNELS_PATH = Path("~/.config/tubekit/channels").expanduser()

_REGISTRARS = (
    validate_compliance,
    upload_video,
    set_thumbnail,
    update_metadata,
    get_video_status,
    get_analytics,
    list_my_videos,
    request_ingest_upload,
    check_oauth,
    get_channel_report,
    get_video_report,
    get_portfolio_report,
    get_comments_digest_tool,
    list_comments_tool,
    get_comment_thread_tool,
    mark_comments_reviewed_tool,
    list_playlists,
    list_playlist_items,
    create_playlist,
    update_playlist,
    add_to_playlist,
    remove_from_playlist,
    reorder_playlist_item,
)


@dataclass
class BuiltApp:
    mcp: FastMCP
    ctx: AppContext
    started_at_unix: int
    # The single per-process TokenAuthenticator the whole HTTP surface shares — the
    # ASGI gate, the actor-stamp middleware, and the ingest routes (audit #5). One
    # instance means one _SlidingWindow (rate limits are not split per surface) and
    # one authenticate() per call (no duplicate auth.token_used rows). Set by
    # attach_http_surface; None until the HTTP surface is wired (stdio never sets it).
    http_authenticator: TokenAuthenticator | None = None


def _make_client_provider(
    injected: Any,
    cls: type[Any],
    token_store: TokenStore,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> Callable[[str], Any]:
    """Return a per-channel upstream-client provider (ADR D9, Plan 04 Seam 9).

    Given a channel alias, the provider returns a client bound to *that* channel's
    stored credential, built lazily and cached per alias — so each channel's calls
    use that channel's own token. When a client is `injected` (the test seam), it
    is returned for every alias unchanged.

    The cache is keyed by the stored refresh-token fingerprint, so a re-consent
    (`tubekit auth setup-channel` on an existing alias) rebuilds the client:
    otherwise the cached client wraps a google-auth ``Credentials`` that pins the
    OLD refresh token AND caches its last access token, and the channel keeps
    using the stale grant until the process restarts (a
    `docker restart` was once the only workaround). Reading the fingerprint per call is
    a cheap fp-column read; construction is still deferred to first use, so
    `build_app` never does a network discovery/refresh on an unconfigured server
    (fresh DB, `--version`, healthz).
    """
    cache: dict[str, tuple[str, Any]] = {}

    def provider(alias: str) -> Any:
        if injected is not None:
            return injected
        cred = token_store.get(alias)
        if cred is None:
            raise RuntimeError(f"no stored credential for channel {alias!r}")
        cached = cache.get(alias)
        if cached is not None and cached[0] == cred.token_fp:
            return cached[1]
        client = cls(
            refresh_token=cred.refresh_token,
            scopes=cred.scopes,
            client_id=client_id,
            client_secret=client_secret,
        )
        cache[alias] = (cred.token_fp, client)
        return client

    return provider


def _make_credentials_provider(
    token_store: TokenStore,
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> Callable[[str], Any]:
    """Return a per-channel OAuth-credentials provider for the check_oauth probe.

    Given a channel alias it refreshes that channel's stored grant against
    Google's OAuth token endpoint (no Data API call → zero quota) and returns the
    live credentials, or raises ``ChannelOAuthExpired`` when the grant no longer
    refreshes. Unlike the upstream-client provider it does NOT cache: a pre-flight
    wants a fresh refresh each time it is asked. The confidential client creds are
    required (google-auth refuses to refresh without them); when unset (tests,
    ``--version``) the probe simply reports the grant as un-refreshable.
    """

    def provider(alias: str) -> Any:
        stored = token_store.get(alias)
        if stored is None:
            raise RuntimeError(f"no stored credential for channel {alias!r}")
        return build_credentials(
            stored, client_id=client_id, client_secret=client_secret
        )

    return provider


def build_app(
    settings: Settings | None = None,
    *,
    actor_type: str,
    actor_id: str,
    channels_path: str | None = None,
    youtube: Any = None,
    analytics: Any = None,
    credentials_for: Callable[[str], Any] | None = None,
) -> BuiltApp:
    """Build the FastMCP app and its AppContext.

    `actor_type`/`actor_id` identify the caller for audit attribution
    (`stdio`/`local` for stdio; `http_token`/<token_id> set per-request on HTTP).

    `channels_path` defaults to the documented registry location
    (`~/.config/tubekit/channels`, ADR §4) when not supplied, so
    `ChannelRegistry.load` is always handed a concrete path and never `None`.

    `youtube`/`analytics` allow the integration suite to inject fake upstream
    clients (network-free); when omitted, the real Plan 04 clients are built
    from the first bootstrapped channel's stored refresh token.

    `credentials_for` likewise lets the integration suite inject a network-free
    OAuth-credentials provider, so the upload path's `oauth_preflight(live_probe=
    True)` does not reach a real google-auth refresh against a fake
    stored token. When omitted, the real per-channel `build_credentials` refresh
    provider is wired (zero Data-API quota, but a live OAuth round-trip).
    """
    settings = settings or Settings()

    configure_tracing(settings)
    configure_logging(settings)
    metrics = configure_metrics(settings)

    engine = make_engine(
        settings.state_db_path, busy_timeout_ms=settings.sqlite_busy_timeout_ms
    )
    resolved_channels_path = (
        Path(channels_path).expanduser()
        if channels_path is not None
        else DEFAULT_CHANNELS_PATH
    )
    # A fresh install has no default registry directory yet: boot with zero
    # channels rather than failing. An explicit path must still exist — a typo
    # should never masquerade as an empty registry.
    if channels_path is None and not resolved_channels_path.exists():
        registry = ChannelRegistry({})
    else:
        registry = ChannelRegistry.load(str(resolved_channels_path))
    token_store = build_token_store(settings, engine)
    # The confidential OAuth client creds are needed at refresh time (not just at
    # bootstrap): google-auth refuses to mint an access token without them. Load
    # them once here and bind them into every per-channel client. When unset
    # (tests, --version) the providers fall back to None and only injected fakes
    # are used.
    client_id, client_secret = (None, None)
    if settings.oauth_client_secrets_path:
        client_id, client_secret = load_client_secret(settings.oauth_client_secrets_path)
    # Per-channel client providers (Seam 9). An injected `youtube`/`analytics`
    # (integration fake) is returned for every alias; otherwise a real client is
    # built per channel from that channel's own stored credential.
    youtube_for = _make_client_provider(
        youtube, YouTubeClient, token_store,
        client_id=client_id, client_secret=client_secret,
    )
    analytics_for = _make_client_provider(
        analytics, AnalyticsClient, token_store,
        client_id=client_id, client_secret=client_secret,
    )
    # OAuth-credentials provider for the check_oauth pre-flight and the upload
    # live-probe (Seam 11). An injected provider (integration fake) is used as-is;
    # otherwise the real per-channel build_credentials refresh is wired. On an
    # unconfigured server the real provider just reports the grant un-refreshable.
    # Zero Data-v3 quota either way.
    credentials_for = credentials_for or _make_credentials_provider(
        token_store, client_id=client_id, client_secret=client_secret,
    )

    # Per Plan 00 Seam 9: no audit/quota/idempotency objects on ServiceDeps —
    # those are module-level functions the services call with deps.engine. The
    # upstream Analytics client is `analytics`; the analytics service module is
    # `analytics_service`.
    ingest_upload_config = (
        IngestUploadConfig(
            url_base=settings.ingest_upload_url_base,
            ttl_seconds=settings.ingest_upload_ttl_seconds,
            max_bytes=settings.ingest_max_bytes,
            max_pending=settings.ingest_max_pending,
        )
        if settings.ingest_upload_url_base is not None
        else None
    )
    deps = ServiceDeps(
        engine=engine,
        registry=registry,
        token_store=token_store,
        youtube_for=youtube_for,
        analytics_for=analytics_for,
        credentials_for=credentials_for,
        compliance_registry=compliance_registry,
        actor=(actor_type, actor_id),
        upload=upload_service,
        compliance=compliance_service,
        thumbnail=thumbnail_service,
        metadata=metadata_service,
        status=status_service,
        analytics_service=analytics_service,
        listing=listing_service,
        ingest=ingest_service,
        preflight=preflight_service,
        channel_report=channel_report_service,
        video_report=video_report_service,
        portfolio_report=portfolio_report_service,
        comments=comments_service,
        playlists=playlists_service,
        ingest_dir=settings.ingest_dir,
        ingest_upload=ingest_upload_config,
        ingest_purge_after_upload=settings.ingest_purge_after_upload,
    )

    # serverInfo.version must be the tubekit-mcp release: without an explicit
    # version FastMCP reports its own library version to MCP clients.
    mcp: FastMCP = FastMCP(name=settings.otel_service_name, version=__version__)
    ctx = AppContext(settings=settings, registry=registry, deps=deps, metrics=metrics)

    for registrar in _REGISTRARS:
        registrar.register(mcp, ctx)

    _register_health(mcp, ctx)

    return BuiltApp(mcp=mcp, ctx=ctx, started_at_unix=int(time.time()))


def _db_status(ctx: AppContext) -> str:
    try:
        with ctx.deps.engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
    except Exception:
        return "error"
    return "ok"


def health_payload(built: BuiltApp, *, allowed_channels: list[str] | None = None) -> dict[str, Any]:
    """The shared /healthz + tubekit.health() payload (ADR D9).

    ``allowed_channels`` narrows the per-channel detail to a token's scope
    (``["*"]`` semantics as in :class:`TokenScope`); ``None`` means no scope
    restriction, which is what the stdio/in-process caller of ``tubekit.health``
    gets. Anonymous HTTP callers do not reach this at all — see
    :func:`public_health_payload`.
    """
    ctx = built.ctx
    channels = []
    for alias in ctx.registry.aliases():
        if allowed_channels is not None and not TokenScope._matches(allowed_channels, alias):
            continue
        cfg = ctx.registry.resolve(alias)
        channels.append(
            {
                "alias": alias,
                # Whether a credential exists — NOT whether it still refreshes.
                # This replaced `oauth_valid_until_unix`, which the persisted
                # store returns as `None` unconditionally (refresh grants carry
                # no expiry it tracks). Five runbooks read that constant `None`
                # as "never bootstrapped" and one as proof a master-key rotation
                # had taken. `check_oauth` is the only honest liveness answer:
                # it performs a real refresh and costs zero quota.
                "oauth_grant_stored": ctx.deps.token_store.fingerprint(alias) is not None,
                "quota_bucket": bucket_for(cfg),
            }
        )
    return {
        **public_health_payload(built),
        "channels": channels,
    }


def public_health_payload(built: BuiltApp) -> dict[str, Any]:
    """The liveness-only subset served to callers without a valid Bearer (#7).

    The full D9 payload names every managed channel and the unix timestamp each
    OAuth grant expires at. Unauthenticated, that is the identity of every
    project hosted on the box, a ready-made dictionary of valid `channel`
    arguments to probe the auth gate with, and the window in which each
    credential is re-consented — none of which a liveness probe needs.
    ``channels_configured`` keeps the one operational signal that survives the
    cut: whether the registry resolved at all.
    """
    ctx = built.ctx
    return {
        "version": __version__,
        "uptime_seconds": int(time.time()) - built.started_at_unix,
        "db_status": _db_status(ctx),
        "otlp_reachable": bool(ctx.settings.otlp_endpoint),
        "channels_configured": len(ctx.registry.aliases()),
    }


def _register_health(mcp: FastMCP, ctx: AppContext) -> None:
    @mcp.tool(name="tubekit.health")
    async def health() -> dict[str, Any]:
        """Health payload (ADR D9). Same shape as HTTP GET /healthz."""
        # `tubekit.health` is channel-less, so the auth gate authorizes it on the
        # tool dimension alone (CHANNELLESS_TOOLS). That exemption is only sound
        # because the listing is narrowed HERE to the caller's own channels — an
        # exemption without service-side filtering hands one tenant the roster of
        # every other. In-process callers have no principal and see everything.
        principal = current_request_principal()
        scope = principal.token_scope if principal is not None else None
        aliases = ctx.registry.aliases()
        if scope is not None:
            aliases = [a for a in aliases if TokenScope._matches(scope.allowed_channels, a)]
        return {
            "version": __version__,
            "db_status": _db_status(ctx),
            "otlp_reachable": bool(ctx.settings.otlp_endpoint),
            "channels": aliases,
        }
