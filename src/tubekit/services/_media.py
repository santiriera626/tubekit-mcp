"""Shared helpers for services that read a client-supplied media path
(``upload_video``, ``set_thumbnail``).

tubekit is a *remote* MCP server: it only sees its own filesystem, so a
client-local path fails to read here. These helpers hash the file and build the
self-correction ``suggestion`` that points the calling agent at the deployment's
ingest convention, so a bad path surfaces as a structured ``validation_error``
instead of a raw ``OSError`` leaking through JSON-RPC as an internal error.
"""

from __future__ import annotations

import hashlib
import os
import os.path
from dataclasses import dataclass

_STAGING_DIRNAME = ".staging"

PURGED = "purged"
PURGE_DISABLED = "disabled"
PURGE_NO_INGEST_DIR = "no_ingest_dir"
PURGE_OUTSIDE_INGEST_DIR = "outside_ingest_dir"
PURGE_STAGING_FILE = "staging_file"
PURGE_NOT_A_REGULAR_FILE = "not_a_regular_file"
PURGE_ALREADY_GONE = "already_gone"


@dataclass(frozen=True)
class PurgeOutcome:
    """Why a source file was (or was not) reclaimed after a confirmed upload."""

    purged: bool
    reason: str
    freed_bytes: int = 0


def _is_contained(root_real: str, path_real: str) -> bool:
    """Whether ``path_real`` sits strictly under ``root_real``.

    Compares path *components*, so a sibling whose name merely shares a prefix
    (``/opt/tubekit-ingest-old`` vs ``/opt/tubekit-ingest``) is not contained.
    Both arguments must already be ``realpath``-resolved.
    """
    if path_real == root_real:
        return False
    return path_real.startswith(root_real.rstrip(os.sep) + os.sep)


def is_media_path_allowed(*, actor_type: str, path: str, ingest_dir: str | None) -> bool:
    """Whether ``actor_type`` may have the server READ ``path`` (audit #2).

    A token's scope authorizes a (channel, tool) pair and nothing more, yet
    ``video_path``/``thumbnail_path`` were opened verbatim: a token valid for one
    channel and one tool could name ``/data/master.key`` or ``/data/state.db``
    and have the server hash it — the bytes then leave inside ``videos.insert`` —
    or probe the filesystem path by path through the ENOENT/EACCES/EISDIR wording
    of the resulting error. The asymmetry gave it away: DELETING was already
    fenced by containment (:func:`purge_ingest_file`), reading was not.

    The boundary enforced is the HTTP transport, not the mere presence of an
    ingest directory. Over stdio the caller already owns the process, and
    uploading from an arbitrary path on their own disk is the whole point of the
    local workflow — there is no privilege to escalate. A deployment with no
    ingest mount has no boundary to draw, so it is left alone rather than
    half-enforced in silence; ``docs/runbooks/vps-deploy.md`` says so explicitly.

    Containment is decided on the resolved realpath of both sides, which defeats
    ``..`` traversal and symlinks planted in the drop zone alike (the brokered
    PUT can write there).
    """
    if actor_type != "http_token" or not ingest_dir:
        return True
    try:
        root_real = os.path.realpath(ingest_dir)
        path_real = os.path.realpath(path)
    except OSError:  # pragma: no cover - realpath rarely raises
        return False
    return _is_contained(root_real, path_real)


def purge_ingest_file(
    ingest_dir: str | None, path: str, *, enabled: bool = True
) -> PurgeOutcome:
    """Reclaim a client-supplied media file once its upload is confirmed.

    The ingest drop zone is transient staging — YouTube holds the canonical copy
    after ``videos.insert`` returns a video_id — but age-based GC alone let
    multi-GB masters occupy the disk for the whole retention window and filled
    the VPS. Purging at the moment of success closes that loop;
    ``tubekit ingest gc`` remains the backstop for orphans and rsync leftovers.

    ``path`` is client-supplied, so deletion is fenced by containment: the
    resolved path must live strictly inside the resolved ``ingest_dir`` (which
    defeats ``..`` traversal and symlink escapes alike), must be a regular file,
    and must not be a ``.staging`` ``.part`` (the ledger owns those — a pending,
    unexpired token is a live resumable upload). Never raises: the upload has
    already succeeded by the time this runs, so every failure is reported in the
    outcome for the caller to audit.
    """
    if not enabled:
        return PurgeOutcome(purged=False, reason=PURGE_DISABLED)
    if not ingest_dir:
        return PurgeOutcome(purged=False, reason=PURGE_NO_INGEST_DIR)

    try:
        root_real = os.path.realpath(ingest_dir)
        path_real = os.path.realpath(path)
    except OSError as exc:  # pragma: no cover - realpath rarely raises
        return PurgeOutcome(purged=False, reason=f"failed:{exc.strerror or exc}")

    if not _is_contained(root_real, path_real):
        return PurgeOutcome(purged=False, reason=PURGE_OUTSIDE_INGEST_DIR)
    if os.path.basename(os.path.dirname(path_real)) == _STAGING_DIRNAME:
        return PurgeOutcome(purged=False, reason=PURGE_STAGING_FILE)

    try:
        st = os.lstat(path_real)
    except FileNotFoundError:
        return PurgeOutcome(purged=False, reason=PURGE_ALREADY_GONE)
    except OSError as exc:
        return PurgeOutcome(purged=False, reason=f"failed:{exc.strerror or exc}")
    if not os.path.isfile(path_real):
        return PurgeOutcome(purged=False, reason=PURGE_NOT_A_REGULAR_FILE)

    try:
        os.remove(path_real)
    except FileNotFoundError:
        return PurgeOutcome(purged=False, reason=PURGE_ALREADY_GONE)
    except OSError as exc:
        return PurgeOutcome(purged=False, reason=f"failed:{exc.strerror or exc}")
    return PurgeOutcome(purged=True, reason=PURGED, freed_bytes=int(st.st_size))


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def ingest_suggestion(
    ingest_dir: str | None, path: str, *, retry_note: str | None = None
) -> str:
    """Self-correction payload for a path the server cannot read.

    When an ingest mount is configured, point the calling agent at a concrete,
    copy-pasteable server-side target path; otherwise explain the remote-disk
    constraint generically. ``retry_note`` appends a caller-specific hint (e.g.
    upload's idempotency-key reuse guidance) to the ingest-mount variant.
    """
    if ingest_dir:
        filename = os.path.basename(path.rstrip("/")) or "<file>"
        target = f"{ingest_dir.rstrip('/')}/{filename}"
        message = (
            "tubekit runs as a remote MCP server and can only read files on its "
            "own filesystem; client-local paths never resolve here. Transfer the "
            "file to the server's ingest volume first, then retry with the "
            f"server-side path '{target}'."
        )
        return f"{message} {retry_note}" if retry_note else message
    return (
        "tubekit runs as a remote MCP server and can only read files on its own "
        "filesystem; client-local paths never resolve here. Transfer the file to "
        "a location readable by the server and pass that server-side path (this "
        "deployment has no ingest directory configured: TUBEKIT_INGEST_DIR)."
    )
