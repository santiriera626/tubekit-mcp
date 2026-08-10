"""run_request_ingest_upload service: issue a one-time brokered upload URL.

MCP/JSON-RPC cannot carry multi-GB blobs, so the binary travels over a separate
HTTP PUT the server brokers: this service validates the declared upload
(channel, filename, size, sha256), persists a pending row in the ingest ledger,
audits the issuance, and returns a copy-pasteable transfer recipe. The PUT
endpoint itself lives at the transport layer (transport/ingest_endpoint.py).
Pure Python — no FastMCP.
"""

from __future__ import annotations

import re

from tubekit.audit.events import ingest_upload_requested
from tubekit.audit.log import append_event
from tubekit.ingest.ledger import count_pending_unexpired, issue
from tubekit.models.envelope import (
    ToolResult,
    ToolResultSuccess,
)
from tubekit.services._common import resolve_channel
from tubekit.services.deps import ServiceDeps
from tubekit.services.errors import PreconditionFailed, ValidationError, to_tool_error

# Plain basename, no path separators, no leading dot/dash (hidden files and
# option-injection), conservative charset so the name is shell-safe in the
# returned curl command.
_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def run_request_ingest_upload(
    *,
    deps: ServiceDeps,
    channel: str,
    filename: str,
    size_bytes: int,
    sha256: str,
    actor: tuple[str, str],
) -> ToolResult:
    actor_type, actor_id = actor
    try:
        cfg = resolve_channel(deps, channel)
    except ValidationError as exc:
        return to_tool_error(exc)

    ingest = deps.ingest_upload
    if ingest is None or deps.ingest_dir is None:
        return to_tool_error(
            PreconditionFailed(
                "This deployment does not broker ingest uploads "
                "(TUBEKIT_INGEST_UPLOAD_URL_BASE / TUBEKIT_INGEST_DIR unset). "
                "Transfer the file to the server's ingest directory by other "
                "means (e.g. rsync) and call upload_video with that path."
            )
        )

    if not _FILENAME_RE.match(filename):
        return to_tool_error(
            ValidationError(
                "filename must be a plain file name (no directories), starting "
                "with an alphanumeric and using only [A-Za-z0-9._-], max 255 chars: "
                f"{filename!r}",
                details={
                    "filename": filename,
                    "suggestion": (
                        "Pass only the base name of the file, e.g. "
                        "'demo_video.mp4' — the server chooses the directory."
                    ),
                },
            )
        )
    if size_bytes <= 0:
        return to_tool_error(
            ValidationError(
                f"size_bytes must be positive, got {size_bytes}",
                details={"size_bytes": size_bytes},
            )
        )
    if size_bytes > ingest.max_bytes:
        return to_tool_error(
            ValidationError(
                f"size_bytes {size_bytes} exceeds this deployment's limit of "
                f"{ingest.max_bytes} bytes",
                details={"size_bytes": size_bytes, "max_bytes": ingest.max_bytes},
            )
        )
    if not _SHA256_RE.match(sha256):
        return to_tool_error(
            ValidationError(
                "sha256 must be 64 lowercase hex characters "
                "(sha256sum of the file to upload)",
                details={"sha256": sha256},
            )
        )

    # Disk-exhaustion guard (audit #4): refuse to mint a new pending upload once
    # the deployment is already holding max_pending of them — each authorizes a
    # PUT that can stage up to max_bytes on disk. Completed/expired tokens are
    # GC-reclaimable and do not count.
    pending = count_pending_unexpired(deps.engine)
    if pending >= ingest.max_pending:
        return to_tool_error(
            PreconditionFailed(
                f"too many pending uploads ({pending}/{ingest.max_pending}); "
                "complete or let existing upload tokens expire before "
                "requesting another",
                details={"pending": pending, "max_pending": ingest.max_pending},
            )
        )

    issued = issue(
        deps.engine,
        channel_alias=cfg.alias,
        filename=filename,
        size_bytes=size_bytes,
        video_sha256=sha256,
        ttl_seconds=ingest.ttl_seconds,
    )
    upload_url = f"{ingest.url_base.rstrip('/')}/ingest/{issued.plain_token}"
    video_path = f"{deps.ingest_dir.rstrip('/')}/{filename}"

    event_type, payload = ingest_upload_requested(
        token_id=issued.record.token_id,
        filename=filename,
        size_bytes=size_bytes,
        video_sha256=sha256,
        expires_at_unix=issued.record.expires_at,
    )
    append_event(
        deps.engine,
        event_type=event_type,
        channel_alias=cfg.alias,
        channel_id=cfg.channel_id,
        actor_type=actor_type,
        actor_id=actor_id,
        payload=payload,
    )

    return ToolResultSuccess(
        data={
            "upload_url": upload_url,
            "method": "PUT",
            "video_path": video_path,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "expires_at_unix": issued.record.expires_at,
            "curl_command": (
                f"curl -fSs -T '{filename}' -H \"Authorization: Bearer "
                f'$TUBEKIT_TOKEN" {upload_url}'
            ),
            "instructions": (
                "PUT the raw file bytes to upload_url with the same Bearer token "
                "used for MCP calls. The server verifies size and sha256, then "
                "publishes the file; on success call upload_video with "
                "video_path. If the transfer is interrupted, resume with the "
                "resume_hint below (HEAD for the byte offset, then PUT the "
                "remaining bytes with a Content-Range). A sha256 mismatch deletes "
                "the staged bytes — that case is a full re-upload, not a resume."
            ),
            "resume_hint": {
                "method": "HEAD",
                "url": upload_url,
                "offset_header": "X-Ingest-Offset",
                "resume_header": "Content-Range: bytes <offset>-<size_bytes-1>/<size_bytes>",
                "note": (
                    "On an interrupted PUT, HEAD upload_url to read X-Ingest-Offset, "
                    "then PUT the bytes from that offset with the Content-Range header."
                ),
            },
        }
    )
