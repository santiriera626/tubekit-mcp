"""Shared plumbing for the Google API clients (ADR D9).

`YouTubeClient` and `AnalyticsClient` are different APIs but the same shape:
build a discovery service from a refresh token, then run every call inside a
manual span with one retry on a transient status and the error taxonomy applied
on the way out. Both carried their own copy of all three pieces.

That duplication is not theoretical: the fix that stopped a local `TypeError`
from being reported as an upstream 503 had to be written twice, once per client,
because the retry loop lived in two places. Written once here, it can only drift
by someone choosing to.

The Google imports stay lazy inside `build_google_service` on purpose: they are
slow, and the client tests monkeypatch `google.oauth2.credentials.Credentials`
and `googleapiclient.discovery.build` after the module is already imported, so
the names must be resolved per call, not at import time.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from opentelemetry.trace import Tracer

from tubekit.upstream.errors import (
    UpstreamError,
    is_retryable_status,
    raise_for_http_status,
)


def build_google_service(
    *,
    service: str,
    version: str,
    refresh_token: str,
    scopes: list[str],
    client_id: str | None = None,
    client_secret: str | None = None,
) -> Any:
    """Build a discovery client for ``service``/``version`` from a refresh token."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials(  # type: ignore[no-untyped-call]
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=scopes,
        client_id=client_id,
        client_secret=client_secret,
    )
    return build(service, version, credentials=creds, cache_discovery=False)


def status_of(error: Exception) -> int | None:
    """HTTP status carried by a googleapiclient error, or None for transport-level."""
    resp = getattr(error, "resp", None)
    status = getattr(resp, "status", None)
    return int(status) if status is not None else None


def call_with_retry(
    *,
    tracer: Tracer,
    api: str,
    operation: str,
    request_factory: Callable[[], Any],
    allow_retry: bool = True,
) -> Any:
    """Execute ``request_factory()`` in a span, retrying a transient failure once.

    ``api`` prefixes the span and every error's ``operation`` (e.g. ``youtube``,
    ``youtubeAnalytics``).

    The request is BUILT outside the try: constructing it is our own code and
    only executing it talks to Google, so a local error must not be mistaken for
    a transport failure, retried, and reported as a 503. It is built inside the
    loop, though — `insert_video` needs a fresh `MediaFileUpload` per attempt,
    since a consumed one cannot be replayed.

    ``allow_retry=False`` is for the NON-idempotent mutation (``videos.insert``):
    a transient failure can arrive AFTER YouTube created the video (a dropped
    connection eats the final response of a completed upload), and a fresh
    ``MediaFileUpload`` restarts from byte 0 — a second video on the channel and
    another 1600 units, with only the second id audited. The failure surfaces to
    the caller, who can check whether the video exists before re-calling.
    """
    with tracer.start_as_current_span(f"{api}.{operation}") as span:
        span.set_attribute("tubekit.upstream", f"{api}.{operation}")
        attempts = 0
        while True:
            attempts += 1
            request = request_factory()
            try:
                return request.execute()
            except Exception as exc:  # googleapiclient.errors.HttpError or transport
                status = status_of(exc)
                if status is None:
                    if allow_retry and attempts <= 1:
                        continue  # single retry on transport-level failure
                    raise UpstreamError(
                        operation=f"{api}.{operation}", http_status=503, message=str(exc)
                    ) from exc
                span.set_attribute("tubekit.upstream.http_status", status)
                if allow_retry and is_retryable_status(status) and attempts <= 1:
                    continue  # exactly one retry
                raise_for_http_status(
                    status=status,
                    operation=f"{api}.{operation}",
                    message=str(exc),
                    exc=exc,
                )
