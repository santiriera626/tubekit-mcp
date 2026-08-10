"""Transport-level brokered media ingest: PUT/HEAD /ingest/{token}.

The one-time token issued by request_ingest_upload is resolved against the
ledger; the per-project Bearer is re-authenticated (defense in depth); the body
is streamed to <ingest_dir>/.staging/<token_id>.part, verified by size + sha256,
then atomically os.replace'd into <ingest_dir>/<filename> — exactly where the
upload_video tool reads it. Pure-core functions (run_ingest_put/run_ingest_head)
take primitives so they unit-test without a TestClient.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import anyio.to_thread
from sqlalchemy.engine import Engine
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response

from tubekit import clock
from tubekit.audit.events import ingest_upload_completed, ingest_upload_failed
from tubekit.audit.log import append_event
from tubekit.ingest import ledger
from tubekit.transport.auth_middleware import (
    AuthError,
    JsonRpcCode,
    Principal,
    TokenAuthenticator,
)

if TYPE_CHECKING:
    from tubekit.server import BuiltApp

_CHUNK = 1024 * 1024  # 1 MiB read-back chunk for sha256 verification


def _parse_content_range_start(value: str | None) -> int | None:
    """Return the start byte of a 'bytes <start>-<end>/<total>' header.

    ``None`` means the header is absent → a fresh full upload (truncate from 0).
    A header that IS present but unparseable raises ``ValueError`` so the caller
    can 416 it, rather than silently restarting a multi-GB upload from byte 0.
    """
    if not value:
        return None
    spec = value.strip().removeprefix("bytes").strip()
    start_str = spec.split("-", 1)[0].strip()
    return int(start_str)  # ValueError on garbage propagates to the caller


@dataclass(frozen=True)
class IngestOutcome:
    status_code: int
    body: dict[str, Any] | None = None
    headers: dict[str, str] = field(default_factory=dict)


def _auth_error_to_outcome(exc: AuthError) -> IngestOutcome:
    if exc.code is JsonRpcCode.AUTH_INSUFFICIENT_SCOPE:
        return IngestOutcome(403, {"error": exc.message})
    if exc.code is JsonRpcCode.RATE_LIMIT_PER_TOKEN:
        retry = str(exc.data.get("retry_after_seconds", 60))
        return IngestOutcome(429, {"error": exc.message}, {"Retry-After": retry})
    return IngestOutcome(401, {"error": exc.message})


def _free_bytes(path: str) -> int:
    """Bytes currently free on the filesystem holding ``path`` (audit #4).

    Wrapped (rather than calling ``os.statvfs`` inline) so the disk-exhaustion
    guard in ``run_ingest_put`` can be exercised deterministically in tests.
    """
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(_CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _channel_id(registry: Any, alias: str) -> str | None:
    if registry is None:
        return None
    try:
        return str(registry.resolve(alias).channel_id)
    except Exception:
        return None


def _audit(
    engine: Engine, registry: Any, record: ledger.IngestUpload,
    principal: Principal, event: tuple[Any, dict[str, Any]],
) -> None:
    event_type, payload = event
    append_event(
        engine, event_type=event_type, channel_alias=record.channel_alias,
        channel_id=_channel_id(registry, record.channel_alias),
        actor_type="http_token", actor_id=principal.token_id, payload=payload,
    )


async def run_ingest_put(
    *,
    engine: Engine,
    ingest_dir: str,
    max_bytes: int,
    authenticator: TokenAuthenticator,
    registry: Any,
    plain_token: str,
    auth_header: str | None,
    client_ip: str,
    content_range: str | None,
    body: AsyncIterator[bytes],
) -> IngestOutcome:
    # Off the event loop: lookup is a blocking SQLite read and authenticate can
    # WRITE (audit rows, last_used_at) — on a contended writer lock either stalls
    # every in-flight request on this worker for up to busy_timeout.
    record = await anyio.to_thread.run_sync(
        lambda: ledger.lookup(engine, plain_token=plain_token)
    )
    if record is None:
        return IngestOutcome(404, {"error": "unknown upload token"})

    # Auth BEFORE revealing token state (completed/expired): a holder of a leaked
    # one-time URL token must not learn the upload's lifecycle without the Bearer.
    # (The unknown-token 404 stays pre-auth — there is no channel to scope against,
    # and a 256-bit token makes enumeration infeasible.)
    try:
        principal = await anyio.to_thread.run_sync(
            lambda: authenticator.authenticate(
                header=auth_header, tool="request_ingest_upload",
                channel=record.channel_alias, client_ip=client_ip,
            )
        )
    except AuthError as exc:
        return _auth_error_to_outcome(exc)

    if record.status == ledger.STATUS_COMPLETED:
        return IngestOutcome(409, {"error": "upload already completed"})
    if record.expires_at <= clock.now_unix():
        return IngestOutcome(410, {"error": "upload token expired"})

    staging = os.path.join(ingest_dir, ".staging")
    os.makedirs(staging, exist_ok=True)
    part = os.path.join(staging, f"{record.token_id}.part")

    existing = os.path.getsize(part) if os.path.exists(part) else 0
    try:
        start = _parse_content_range_start(content_range)
    except ValueError:
        return IngestOutcome(416, {"error": "malformed Content-Range header",
                                   "expected_offset": existing},
                             {"X-Ingest-Offset": str(existing)})
    if start is None:
        written = 0  # fresh full upload: truncated below, once the lock is held
    else:
        if start != existing:
            return IngestOutcome(416, {"error": "range start does not match bytes on disk",
                                       "expected_offset": existing},
                                 {"X-Ingest-Offset": str(existing)})
        written = existing  # resume: append from here

    # Disk-exhaustion guard (audit #4): refuse before writing a byte if the staging
    # filesystem cannot hold the bytes still to come. Catches the fill-the-disk
    # attack at the door instead of dying mid-write with a half-staged .part.
    remaining = record.size_bytes - written
    if _free_bytes(staging) < remaining:
        return IngestOutcome(507, {"error": "insufficient storage to stage upload",
                                   "required_bytes": remaining})

    # O_CREAT|O_WRONLY *without* O_TRUNC. Opening "wb" truncated the file before
    # the flock was even attempted, so a second concurrent PUT emptied the first
    # one's .part to zero and only *then* got its 409: the refusal was right and
    # the damage was already done, because the winner kept appending at its own
    # offset into a hole-punched file whose sha256 could only fail (audit #12
    # closed the window after the write; this is the one before it).
    # 0o600 hardens NEW .part files; ones already on disk keep their mode.
    fd = os.open(part, os.O_CREAT | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Not one byte of the file has been touched at this point.
            return IngestOutcome(409, {"error": "another upload is in progress"})
        # Only now, holding the lock, is it safe to act on what is on disk. The
        # size is re-read here because the pre-lock reading could be stale.
        actual = os.fstat(fh.fileno()).st_size
        if start is None:
            fh.truncate(0)
            fh.seek(0)
            written = 0
        else:
            if actual != existing:
                return IngestOutcome(
                    416,
                    {"error": "range start does not match bytes on disk",
                     "expected_offset": actual},
                    {"X-Ingest-Offset": str(actual)},
                )
            fh.seek(actual)
            written = actual
        async for chunk in body:
            written += len(chunk)
            if written > record.size_bytes or written > max_bytes:
                fh.close()
                os.remove(part)
                return IngestOutcome(413, {"error": "body exceeds declared size"})
            fh.write(chunk)
        fh.flush()
        # fsync flushes (potentially many GB of) OS buffers to disk; offload it so it
        # cannot freeze the single uvicorn event loop (audit finding #1).
        await anyio.to_thread.run_sync(os.fsync, fh.fileno())

        if written < record.size_bytes:
            # The transfer was interrupted (short stream). Keep the .part so the
            # client can resume via HEAD + Content-Range from this offset.
            return IngestOutcome(202, {"received": written, "expected": record.size_bytes},
                                 {"X-Ingest-Offset": str(written)})

        # Verify + claim + publish run while the exclusive flock acquired above is
        # STILL held (audit #12): releasing it after the write left a window in
        # which a second concurrent PUT for this token could truncate/rewrite the
        # .part between hashing and publish (spurious 422 + loss of bytes in
        # flight). Holding it through os.replace serialises same-token writers.

        # Reading the whole staged file back to hash it is O(file size); offload it off
        # the event loop so verifying a multi-GB upload does not block every call (#1).
        digest = await anyio.to_thread.run_sync(_sha256_file, part)
        if digest != record.video_sha256:
            os.remove(part)
            _audit(engine, registry, record, principal,
                   ingest_upload_failed(token_id=record.token_id,
                                        filename=record.filename, reason="sha256_mismatch"))
            return IngestOutcome(422, {"error": "sha256 mismatch",
                                       "expected": record.video_sha256, "got": digest})

        # Defense-in-depth: re-validate the filename at the write sink, not just at
        # issuance. A future relaxed regex / migration / second issuance path must not
        # silently re-open arbitrary write through a trusted-but-unsafe DB value.
        if os.path.basename(record.filename) != record.filename or record.filename in ("", ".", ".."):
            os.remove(part)
            _audit(engine, registry, record, principal,
                   ingest_upload_failed(token_id=record.token_id,
                                        filename=record.filename, reason="unsafe_filename"))
            return IngestOutcome(422, {"error": "unsafe stored filename"})

        published = os.path.join(ingest_dir, record.filename)
        # No-overwrite (audit #13): the single-use gate below is per-token, not
        # per-filename, so two tokens declaring the same filename would otherwise
        # let the second clobber the first's published media (upload_video reads it
        # by path). Refuse with 409 unless the bytes already there are identical
        # (then it is an idempotent no-op). The size check gates the O(file) hash.
        if os.path.exists(published):
            identical = (
                os.path.getsize(published) == record.size_bytes
                and await anyio.to_thread.run_sync(_sha256_file, published) == digest
            )
            if not identical:
                os.remove(part)
                _audit(engine, registry, record, principal,
                       ingest_upload_failed(token_id=record.token_id,
                                            filename=record.filename,
                                            reason="filename_conflict"))
                return IngestOutcome(409, {"error": "a different file with this name "
                                           "is already published; request a new upload "
                                           "with a unique filename",
                                           "filename": record.filename})
            # Byte-identical content already published: idempotent success. This
            # consumes the one-time token exactly like the 201 below, so it must
            # leave the same attribution row — it was the only success path that
            # did not, while all three failure paths audit, so the chain recorded
            # every failure and one of the two successes. Only audit when THIS
            # request won the claim: on the race where a concurrent PUT already
            # consumed the token, a row here would attest an upload we did not
            # broker. `ingest_dir` is global rather than per-channel, so the
            # video_path returned may name a file another channel's token
            # published — which is exactly when the row matters most.
            os.remove(part)
            if ledger.mark_completed_if_pending(engine, token_id=record.token_id):
                _audit(engine, registry, record, principal,
                       ingest_upload_completed(token_id=record.token_id,
                                               filename=record.filename,
                                               size_bytes=record.size_bytes,
                                               video_sha256=record.video_sha256))
            return IngestOutcome(200, {"video_path": published, "sha256": digest,
                                       "size_bytes": record.size_bytes})

        # Atomic single-use gate BEFORE publishing: the top-of-handler pending check
        # is a TOCTOU race; this conditional claim is the real gate. If a concurrent
        # PUT already consumed the token, discard our staged copy and report 409
        # rather than double-publishing.
        if not ledger.mark_completed_if_pending(engine, token_id=record.token_id):
            os.remove(part)
            return IngestOutcome(409, {"error": "upload already completed"})

        os.replace(part, published)
        # Reset the retention clock to publish time (audit #25): os.replace keeps the
        # .part's mtime, so a slowly-staged/resumed upload would otherwise inherit an
        # old mtime and could be GC'd before its published retention window elapses.
        os.utime(published, None)
        _audit(engine, registry, record, principal,
               ingest_upload_completed(token_id=record.token_id, filename=record.filename,
                                       size_bytes=record.size_bytes,
                                       video_sha256=record.video_sha256))
        return IngestOutcome(201, {"video_path": published, "sha256": digest,
                                   "size_bytes": record.size_bytes})


async def run_ingest_head(
    *,
    engine: Engine,
    ingest_dir: str,
    authenticator: TokenAuthenticator,
    plain_token: str,
    auth_header: str | None,
    client_ip: str,
) -> IngestOutcome:
    """Report how many bytes are already staged so a client can resume a PUT."""
    record = await anyio.to_thread.run_sync(
        lambda: ledger.lookup(engine, plain_token=plain_token)
    )
    if record is None:
        return IngestOutcome(404, {"error": "unknown upload token"})
    # Auth before revealing token state (mirrors run_ingest_put, thread offload
    # included — authenticate can write on failure outcomes).
    try:
        await anyio.to_thread.run_sync(
            lambda: authenticator.authenticate(
                header=auth_header, tool="request_ingest_upload",
                channel=record.channel_alias, client_ip=client_ip,
            )
        )
    except AuthError as exc:
        return _auth_error_to_outcome(exc)
    if record.status == ledger.STATUS_COMPLETED:
        return IngestOutcome(409, {"error": "upload already completed"})
    if record.expires_at <= clock.now_unix():
        return IngestOutcome(410, {"error": "upload token expired"})
    part = os.path.join(ingest_dir, ".staging", f"{record.token_id}.part")
    offset = os.path.getsize(part) if os.path.exists(part) else 0
    return IngestOutcome(200, None, {"X-Ingest-Offset": str(offset),
                                     "X-Ingest-Size": str(record.size_bytes)})


def attach_ingest_routes(built: BuiltApp) -> None:
    """Mount PUT/HEAD /ingest/{token} on the FastMCP app (alongside /healthz).

    The handler delegates to the pure core; deps come from built.ctx. When the
    deployment does not broker uploads (ingest_dir/ingest_upload unset) the route
    returns 404 so the surface is not advertised.
    """
    deps = built.ctx.deps
    registry = built.ctx.registry
    # Share the surface-wide authenticator (audit #5) so the ingest routes draw on
    # the same per-token rate-limit window as the gate and stamp middleware, instead
    # of a third uncoordinated _SlidingWindow. Fall back to a private one only if the
    # HTTP surface was not wired (defensive; attach_http_surface always sets it).
    authenticator = built.http_authenticator or TokenAuthenticator(deps.engine)

    def _client_ip(request: Request) -> str:
        return request.client.host if request.client else "0.0.0.0"

    def _to_response(out: IngestOutcome) -> Response:
        if out.body is None:
            return Response(status_code=out.status_code, headers=out.headers)
        return JSONResponse(out.body, status_code=out.status_code, headers=out.headers)

    def _disabled() -> IngestOutcome:
        return IngestOutcome(404, {"error": "this deployment does not broker uploads"})

    @built.mcp.custom_route("/ingest/{token}", methods=["PUT"])
    async def ingest_put(request: Request) -> Response:
        if deps.ingest_dir is None or deps.ingest_upload is None:
            return _to_response(_disabled())

        async def _body() -> AsyncIterator[bytes]:
            try:
                async for chunk in request.stream():
                    yield chunk
            except ClientDisconnect:
                return

        out = await run_ingest_put(
            engine=deps.engine, ingest_dir=deps.ingest_dir,
            max_bytes=deps.ingest_upload.max_bytes, authenticator=authenticator,
            registry=registry, plain_token=request.path_params["token"],
            auth_header=request.headers.get("authorization"),
            client_ip=_client_ip(request),
            content_range=request.headers.get("content-range"), body=_body(),
        )
        return _to_response(out)

    @built.mcp.custom_route("/ingest/{token}", methods=["HEAD"])
    async def ingest_head(request: Request) -> Response:
        if deps.ingest_dir is None or deps.ingest_upload is None:
            return _to_response(_disabled())
        out = await run_ingest_head(
            engine=deps.engine, ingest_dir=deps.ingest_dir, authenticator=authenticator,
            plain_token=request.path_params["token"],
            auth_header=request.headers.get("authorization"), client_ip=_client_ip(request),
        )
        return _to_response(out)
