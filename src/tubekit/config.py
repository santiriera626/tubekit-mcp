"""Runtime settings (ADR §1.3, D9, D2)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

TokenBackend = Literal["sqlite_fernet", "oracle_vault", "in_memory"]
LogFormat = Literal["json", "console"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TUBEKIT_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # storage
    state_db_path: str = Field(default="state.db")
    token_backend: TokenBackend = "sqlite_fernet"
    master_key_path: str = Field(default="~/.config/tubekit/master.key")
    # SQLite busy_timeout in milliseconds — how long a writer waits for the lock
    # before raising SQLITE_BUSY. Set explicitly (the implicit pysqlite default is
    # also 5000) so it is configurable and visible once thread offload (audit #1)
    # enables real write concurrency (audit #26).
    sqlite_busy_timeout_ms: int = Field(default=5000, ge=0)

    # oauth — client_secret.json for the confidential (Desktop/Web) client.
    # Required at runtime: google-auth refuses to refresh an access token without
    # client_id/client_secret, so every channel tool would fail without this.
    oauth_client_secrets_path: str | None = None

    # media ingest — server-side directory where clients drop video files before
    # calling upload_video (the server only reads its own filesystem). Used to
    # build the self-correction suggestion when video_path is unreadable; None
    # means this deployment has no ingest mount.
    ingest_dir: str | None = None

    # brokered ingest upload (request_ingest_upload + PUT /ingest/<token>).
    # url_base is the public origin clients reach the server at (e.g.
    # https://tubekit.example.com); None disables the tool. TTL bounds the
    # one-time token lifetime; max_bytes caps a single uploaded file (20 GiB).
    ingest_upload_url_base: str | None = None
    ingest_upload_ttl_seconds: int = Field(default=3600, ge=60)
    ingest_max_bytes: int = Field(default=21_474_836_480, ge=1)
    # Cap on concurrent pending-and-unexpired upload tokens (audit #4): each one
    # authorizes a PUT that can stage up to ingest_max_bytes on disk, so an
    # unbounded count is a disk-exhaustion DoS. Completed/expired tokens don't
    # count (their staging is GC-reclaimable).
    ingest_max_pending: int = Field(default=32, ge=1)
    # Close the staging lifecycle: delete the source file from ingest_dir once
    # upload_video / set_thumbnail confirm the upstream call.
    # YouTube holds the canonical copy from that moment, and age-based GC alone
    # let multi-GB masters hold the disk for the whole retention window. Set to
    # false to keep every file until `tubekit ingest gc` reclaims it by age.
    ingest_purge_after_upload: bool = True

    # HTTP server (uvicorn) — knobs for the streamable-HTTP/SSE transport so a
    # long-session drop can be tuned without a code change (audit
    # #10). Defaults match uvicorn's own behaviour: keepalive 5s, no concurrency
    # cap, no graceful-shutdown timeout. Raise keepalive for long SSE sessions
    # and align it with the Traefik idle timeout.
    http_keepalive_timeout: int = Field(default=5, ge=0)
    http_limit_concurrency: int | None = Field(default=None, ge=1)
    http_graceful_shutdown_timeout: int | None = Field(default=None, ge=0)
    # Max bytes the ASGI auth gate buffers for a single JSON-RPC POST before it
    # authenticates (H1: pre-auth memory-exhaustion DoS guard). MCP control frames
    # (initialize, tools/call, notifications) are tiny — large media is streamed
    # through /ingest, which bypasses this gate — so a few MiB is ample. An
    # oversized body (by Content-Length or as it streams) is rejected with a 413
    # JSON-RPC -32600 without being buffered into memory.
    http_max_jsonrpc_body: int = Field(default=4 * 1024 * 1024, ge=1024)
    # Comma-separated IPs/CIDRs of the reverse proxy whose X-Forwarded-* headers
    # uvicorn may trust. None (the default) leaves uvicorn's own behaviour
    # untouched, which trusts only 127.0.0.1 — so behind Traefik on a Docker
    # bridge the headers are DISCARDED, and two things break together: the
    # client_ip sealed into every audit row is the proxy's, identical for every
    # token and every caller (#5), and scope["scheme"] stays "http", so absolute
    # redirects leave in clear text (#11). Set it to the proxy's real subnet.
    http_forwarded_allow_ips: str | None = None

    # MCP streamable-HTTP resumability (the session-drop recovery half). Off by default
    # so the transport is unchanged until opted in. When enabled, an in-memory
    # event store lets a dropped SSE stream resume (client reconnects with
    # Last-Event-ID and the server replays missed events) and the retry interval
    # is advertised to the client. retry_interval is a no-op without the event
    # store (MCP SDK contract), so the flag gates both. Preventing the drop in the
    # first place is a Traefik idle-timeout raise on the MCP router (infra).
    http_sse_resumable: bool = Field(default=False)
    http_sse_retry_interval_ms: int = Field(default=2000, ge=0)

    # audit
    audit_retention_days: int = Field(default=365, ge=1)

    # telemetry
    otlp_endpoint: str | None = None
    otel_service_name: str = "tubekit-mcp"
    otel_sampling_ratio: float = Field(default=1.0, ge=0.0, le=1.0)

    # logging
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: LogFormat = "json"

    env: Literal["dev", "staging", "prod"] = "dev"

    @field_validator("http_forwarded_allow_ips")
    @classmethod
    def _reject_wildcard_proxy_trust(cls, value: str | None) -> str | None:
        """Refuse `*`, which turns the #5 fix into its own opposite.

        uvicorn's `get_trusted_client_address` walks X-Forwarded-For from the
        right and returns the first host NOT in the trusted set. With a tight
        CIDR that is the peer Traefik actually observed, which a client cannot
        forge. With `*` every entry is trusted, so it returns the LEFTMOST one —
        a value the caller writes verbatim. Every `auth.token_used` row in the
        sealed append-only chain would then carry whatever IP the caller chose,
        which is worse than today's honest constant.
        """
        if value is None:
            return None
        # compose.prod.yaml passes `${TUBEKIT_HTTP_FORWARDED_ALLOW_IPS:-}`, which
        # substitutes an EMPTY STRING rather than omitting the variable when the
        # operator has not set it. Treat that as unset: handing "" to uvicorn
        # would enable ProxyHeadersMiddleware with an empty trusted set, which
        # is neither the old behaviour nor the intended one.
        stripped = value.strip()
        if not stripped:
            return None
        if "*" in stripped:
            raise ValueError(
                "http_forwarded_allow_ips must not contain '*': trusting every hop "
                "lets a caller forge X-Forwarded-For and seal audit rows with an IP "
                "of their choosing. Set the reverse proxy's real IP or CIDR."
            )
        return stripped
