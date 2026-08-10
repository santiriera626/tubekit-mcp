"""Audit event-type catalog and typed payload builders (ADR D3).

Each builder returns ``(EventType, payload)`` where ``payload`` is a plain JSON-able
dict carrying ONLY the fields the ADR D3 catalog lists "after channel_alias,
channel_id". ``channel_alias`` and ``channel_id`` are written as columns by
``append_event`` and never duplicated into the payload.

NON-NEGOTIABLE (ADR D3 point 1, D9 privacy): no plain secret ever enters a payload.
Refresh tokens, Bearer tokens, master keys, OAuth authorization codes appear only as
fingerprints (``sha256(secret)[:8]``). Client IPs are truncated to a /24 prefix.
"""

from __future__ import annotations

import ipaddress
from enum import StrEnum
from typing import Any

Payload = dict[str, Any]
Event = tuple["EventType", Payload]


class EventType(StrEnum):
    VIDEO_UPLOADED = "video.uploaded"
    VIDEO_THUMBNAIL_SET = "video.thumbnail_set"
    VIDEO_METADATA_UPDATED = "video.metadata_updated"
    OAUTH_TOKEN_GRANTED = "oauth.token_granted"
    OAUTH_TOKEN_REFRESHED = "oauth.token_refreshed"
    OAUTH_TOKEN_REVOKED = "oauth.token_revoked"
    OAUTH_MASTER_KEY_ROTATED = "oauth.master_key_rotated"
    COMPLIANCE_VALIDATION_RUN = "compliance.validation_run"
    RATE_LIMIT_QUOTA_EXCEEDED = "rate_limit.quota_exceeded"
    OAUTH_TOKEN_EXPIRED_DETECTED = "oauth.token_expired_detected"
    IDEMPOTENCY_CONFLICT_DETECTED = "idempotency.conflict_detected"
    AUTH_TOKEN_USED = "auth.token_used"
    SEGMENT_SEALED = "audit.segment_sealed"
    INGEST_UPLOAD_REQUESTED = "ingest.upload_requested"
    INGEST_UPLOAD_COMPLETED = "ingest.upload_completed"
    INGEST_UPLOAD_FAILED = "ingest.upload_failed"
    INGEST_FILE_PURGED = "ingest.file_purged"
    PLAYLIST_CREATED = "playlist.created"
    PLAYLIST_UPDATED = "playlist.updated"
    PLAYLIST_ITEM_ADDED = "playlist.item_added"
    PLAYLIST_ITEM_REMOVED = "playlist.item_removed"
    PLAYLIST_ITEM_MOVED = "playlist.item_moved"


def _ip_slash24(client_ip: str) -> str:
    """Return the /24 (IPv4) or /24-equivalent network prefix for ``client_ip``.

    The full client IP is PII and MUST NOT be persisted (ADR D3 point 6, D9). We
    raise ValueError on a malformed address rather than silently storing garbage.
    """
    addr = ipaddress.ip_address(client_ip)  # raises ValueError on malformed input
    network = ipaddress.ip_network(f"{addr}/24", strict=False)
    return str(network)


def video_uploaded(
    *, video_id: str, idempotency_key: str, ai_disclosure: bool, video_sha256: str
) -> Event:
    return EventType.VIDEO_UPLOADED, {
        "video_id": video_id,
        "idempotency_key": idempotency_key,
        "ai_disclosure": ai_disclosure,
        "video_sha256": video_sha256,
    }


def video_thumbnail_set(*, video_id: str, thumbnail_sha256: str) -> Event:
    return EventType.VIDEO_THUMBNAIL_SET, {
        "video_id": video_id,
        "thumbnail_sha256": thumbnail_sha256,
    }


def video_metadata_updated(
    *, video_id: str, fields_changed: dict[str, dict[str, Any]]
) -> Event:
    return EventType.VIDEO_METADATA_UPDATED, {
        "video_id": video_id,
        "fields_changed": fields_changed,
    }


def oauth_token_granted(*, scopes: list[str], token_fp: str, flow: str) -> Event:
    return EventType.OAUTH_TOKEN_GRANTED, {
        "scopes": scopes,
        "token_fp": token_fp,
        "flow": flow,
    }


def oauth_token_refreshed(*, old_token_fp: str, new_token_fp: str) -> Event:
    return EventType.OAUTH_TOKEN_REFRESHED, {
        "old_token_fp": old_token_fp,
        "new_token_fp": new_token_fp,
    }


def oauth_token_revoked(*, reason: str) -> Event:
    return EventType.OAUTH_TOKEN_REVOKED, {"reason": reason}


def compliance_validation_run(
    *, input_sha256: str, passed: bool, violations: list[dict[str, str]]
) -> Event:
    return EventType.COMPLIANCE_VALIDATION_RUN, {
        "input_sha256": input_sha256,
        "passed": passed,
        "violations": violations,
    }


def rate_limit_quota_exceeded(
    *,
    bucket_key: str,
    tool: str,
    units_required: int,
    units_remaining: int,
    quota_per_day: int,
) -> Event:
    return EventType.RATE_LIMIT_QUOTA_EXCEEDED, {
        "bucket_key": bucket_key,
        "tool": tool,
        "units_required": units_required,
        "units_remaining": units_remaining,
        "quota_per_day": quota_per_day,
    }


def oauth_master_key_rotated(*, token_fp: str, rows_rotated: int) -> Event:
    """One row per credential re-encrypted under a new master key (audit #1).

    Deliberately NOT an ``old_fp -> new_fp`` transition like
    ``oauth.token_refreshed``: the fingerprint is taken over the plaintext
    refresh token, which a master-key rotation does not touch. Nothing about the
    grant changes — only the key it sits under — so ``token_fp`` is here to say
    WHICH credential the row is about, and ``rows_rotated`` groups every row of a
    single rotation into one operation.
    """
    return EventType.OAUTH_MASTER_KEY_ROTATED, {
        "token_fp": token_fp,
        "rows_rotated": rows_rotated,
    }


def oauth_token_expired_detected(
    *, token_fp: str, last_refresh_attempt_at: int, upstream_error_message: str
) -> Event:
    return EventType.OAUTH_TOKEN_EXPIRED_DETECTED, {
        "token_fp": token_fp,
        "last_refresh_attempt_at": last_refresh_attempt_at,
        "upstream_error_message": upstream_error_message,
    }


def idempotency_conflict_detected(
    *, idempotency_key: str, stored_video_sha256: str, submitted_video_sha256: str
) -> Event:
    return EventType.IDEMPOTENCY_CONFLICT_DETECTED, {
        "idempotency_key": idempotency_key,
        "stored_video_sha256": stored_video_sha256,
        "submitted_video_sha256": submitted_video_sha256,
    }


def auth_token_used(*, tool: str, client_ip: str, outcome: str) -> Event:
    return EventType.AUTH_TOKEN_USED, {
        "tool": tool,
        "client_ip_prefix": _ip_slash24(client_ip),
        "outcome": outcome,
    }


def ingest_upload_requested(
    *,
    token_id: str,
    filename: str,
    size_bytes: int,
    video_sha256: str,
    expires_at_unix: int,
) -> Event:
    """A one-time ingest upload URL was issued. ``token_id`` is the row id —
    NEVER the plain token (the URL token is a bearer secret, D3 point 1)."""
    return EventType.INGEST_UPLOAD_REQUESTED, {
        "token_id": token_id,
        "filename": filename,
        "size_bytes": size_bytes,
        "video_sha256": video_sha256,
        "expires_at_unix": expires_at_unix,
    }


def ingest_upload_completed(
    *, token_id: str, filename: str, size_bytes: int, video_sha256: str
) -> Event:
    return EventType.INGEST_UPLOAD_COMPLETED, {
        "token_id": token_id,
        "filename": filename,
        "size_bytes": size_bytes,
        "video_sha256": video_sha256,
    }


def ingest_file_purged(
    *, filename: str, purged: bool, reason: str, freed_bytes: int, tool: str
) -> Event:
    """A confirmed upload's staging file was (or was not) reclaimed.

    Always audited, including the skips and failures: a purge that silently does
    nothing is how the drop zone filled the VPS disk in the first place
   . Only the basename is recorded — the full path adds nothing and
    the directory is deployment config.
    """
    return EventType.INGEST_FILE_PURGED, {
        "filename": filename,
        "purged": purged,
        "reason": reason,
        "freed_bytes": freed_bytes,
        "tool": tool,
    }


def ingest_upload_failed(*, token_id: str, filename: str, reason: str) -> Event:
    return EventType.INGEST_UPLOAD_FAILED, {
        "token_id": token_id,
        "filename": filename,
        "reason": reason,
    }


def segment_sealed(
    *,
    segment_index: int,
    from_seq: int,
    to_seq: int,
    row_count: int,
    segment_master_hash: str,
    export_path: str,
) -> Event:
    return EventType.SEGMENT_SEALED, {
        "segment_index": segment_index,
        "from_seq": from_seq,
        "to_seq": to_seq,
        "row_count": row_count,
        "segment_master_hash": segment_master_hash,
        "export_path": export_path,
    }
