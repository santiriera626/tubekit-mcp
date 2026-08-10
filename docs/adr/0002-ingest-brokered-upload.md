# ADR 0002 — Brokered media ingest: `PUT /ingest/{token}`

**Status:** Accepted
**Date:** 2026-06-16
**Authors:** sriera
**Supersedes:** the rsync/scp `:ro` convention of PR #12 (kept only as an ssh fallback)
**Related:** ADR 0001 (D5 quota, D7 HTTP auth, D11 transport topology).

---

## 1. Context

`upload_video(video_path)` opens `video_path` on the **server** filesystem, not
the client's. On a remote deployment a client-local path can never resolve. The
first fix (PR #12) was a documented rsync/scp convention: the client copies the
file to `/opt/tubekit-ingest` over WireGuard, then calls
`upload_video("/ingest/<file>")`. That works but forces the client to hold ssh
access to the VPS and to run a transfer step **outside** the MCP.

Goal: make the whole transfer orchestrable by the agent via tools + HTTP, **no
ssh**. MCP/JSON-RPC cannot carry multi-GB blobs (base64 +33%, message-size
limits, whole-file buffering in memory), so the binary must travel over a
separate HTTP channel — but tubekit can **broker** that transfer behind the same
per-client Bearer auth.

This ADR records the design *as built and merged* (the original spec plus the
hardening from audit findings #4/#12/#13/#25, 2026-06-15).

## 2. Decision

Add a brokered upload subsystem with two halves:

1. An MCP tool, `request_ingest_upload(channel, filename, size_bytes, sha256)`,
   that mints a **single-use, channel-bound, TTL-limited** capability token,
   persists a `pending` row in `ingest_uploads` (stores only `sha256_token`,
   mirroring `api_tokens`, ADR D7), audits the issuance, and returns the upload
   URL, a ready-to-run `curl` recipe, and the server-side `video_path`.
2. An HTTP endpoint, `PUT`/`HEAD /ingest/{token}`, mounted alongside `/healthz`
   in `attach_http_surface`, that streams the blob to staging, verifies it, and
   atomically publishes it where `upload_video` later reads it.

### D1 — `/ingest` is read-write (overrides PR #12 `:ro`)

The endpoint must write the blob to `/ingest/<file>`. Atomic publish
(`os.replace` after sha256 verification) needs staging and drop zone on the
**same filesystem** with the container able to write. The `:ro` invariant ("the
server never mutates media") is fundamentally incompatible with brokering and is
consciously traded away.

- The restic backup concern from PR #12 is unaffected: `/opt/tubekit-ingest`
  stays a **sibling** of `/opt/tubekit` (not nested), so it is still excluded
  from backup.
- The threat model does not meaningfully change: the container already uploads
  to YouTube with OAuth credentials; a compromised container is already
  catastrophic.
- Rejected alternative: keep `:ro` + a host-side publisher moving verified files
  from a rw staging volume into the `:ro` drop zone. Declined — it adds a
  component outside the container/repo, is harder to test, and splits publish
  logic across two places.

### D2 — Resumable append (not naive clean-retry, not full tus)

For a ~5.4 GB transfer over WireGuard, naive "re-PUT the whole file" may never
converge if drops happen mid-transfer; full tus/resumable-session is more
surface than a v1 needs. Chosen middle path:

- **Happy path stays a one-liner:** `PUT` without `Content-Range` truncates the
  `.part` and streams from byte 0.
- **Resume after a drop:** the client discovers bytes-on-disk via `HEAD`
  (`X-Ingest-Offset`) and continues with `Content-Range` from the last received
  byte instead of restarting.

### Endpoint contract — `PUT /ingest/{token}` (and `HEAD`)

The handler resolves the token against the ledger **before** reading the body:

| Situation | HTTP code |
|-----------|-----------|
| unknown token | `404 Not Found` |
| expired (`expires_at` in the past) | `410 Gone` |
| already `completed` | `409 Conflict` |
| missing / malformed / revoked / expired Bearer | `401 Unauthorized` |
| Bearer valid but scope excludes `(channel, request_ingest_upload)` | `403 Forbidden` |
| per-token rate limit | `429` + `Retry-After` |
| insufficient free disk for declared `size_bytes` | `507 Insufficient Storage` |
| body exceeds declared `size_bytes` | `413 Payload Too Large` |
| `Content-Range` `start` ≠ bytes already on disk | `416` + expected offset |
| concurrent PUT on the same token (`.part` locked) | `409 Conflict` |
| final sha256 ≠ declared | `422 Unprocessable Entity` (`.part` deleted, token stays `pending`) |
| destination exists with different bytes | `409 Conflict` |
| success (or idempotent re-PUT of identical bytes) | `201 Created` + `{video_path, sha256, size_bytes}` |

`HEAD /ingest/{token}` returns `X-Ingest-Offset: <bytes-on-disk>` (0 if no
`.part`). Same auth + ledger checks as `PUT`.

### Authentication (defense in depth)

Reuses `TokenAuthenticator.authenticate(header, tool="request_ingest_upload",
channel=record.channel_alias, client_ip)`. The `ing_` URL token is a one-time,
channel-bound capability **and** the same per-project Bearer with scope for that
channel is required. `AuthError` codes map:
`AUTH_REQUIRED/INVALID/REVOKED/EXPIRED → 401`, `INSUFFICIENT_SCOPE → 403`,
`RATE_LIMIT_PER_TOKEN → 429`. **No YouTube quota** is touched by this endpoint.

### Streaming, verification, atomic publish

- Body is written in chunks to `/ingest/.staging/<token_id>.part` — never
  buffered whole in memory. Streaming aborts with `413` if it would exceed
  `size_bytes`.
- A `flock` serialises PUTs for one token; the lock is **held across verify and
  publish** (audit #12 TOCTOU fix), so a concurrent PUT gets `409` and cannot
  truncate the `.part` between write and verify.
- When `size(.part) == size_bytes`: the full `.part` is re-hashed from disk
  (uniform for one-shot and resumed transfers) and compared to the declared
  sha256:
  - **match** → `fsync` → `os.replace(.part, /ingest/<filename>)` (atomic, same
    filesystem) → `os.utime(published)` to start the retention clock at publish
    (audit #25) → `ledger.mark_completed` → audit `ingest.upload.completed` →
    `201`. If the destination already exists, `201` only when bytes are
    byte-identical; otherwise `409` (audit #13 — no silent overwrite).
  - **mismatch** → delete `.part`, token stays `pending` → audit
    `ingest.upload.failed` → `422`.

### Resource discipline (audit #4)

- Per-token / global cap on **pending** uploads: `ledger.count_pending_unexpired`
  + `Settings.ingest_max_pending` (default 32). `request_ingest_upload` returns
  `precondition_failed` past the cap.
- `os.statvfs` free-space check against `record.size_bytes` before accepting the
  body → `507`.
- Per-file `size_bytes <= ingest_max_bytes` (default 20 GiB) preserved; GC
  cadence + TTL bound the staging footprint.

## 3. Consequences

**Positive.** End-to-end upload with no ssh; the agent drives the whole flow.
Bytes never transit MCP. sha256 + size verification before publish. Single-use,
TTL'd, channel-scoped capability with full audit attribution. Resumable over
flaky links.

**Costs accepted.** `/ingest` is rw (D1) — a conscious trade against the
"server never mutates media" invariant, bounded by the unchanged
compromised-container threat model. The full re-hash on completion is O(filesize)
disk I/O, offloaded to a worker thread (audit #1) so it does not block the event
loop. Brokering requires `TUBEKIT_INGEST_UPLOAD_URL_BASE`; unset → the tool
returns `precondition_failed` and only the rsync fallback applies.

**Config.** `TUBEKIT_INGEST_UPLOAD_URL_BASE`, `TUBEKIT_INGEST_UPLOAD_TTL_SECONDS`,
`TUBEKIT_INGEST_MAX_BYTES`, `TUBEKIT_INGEST_MAX_PENDING`. See README and the VPS
runbook for the volume mount, drop-zone ownership, and retention policy.

## 4. Out of scope (deferred)

- Full tus/resumable-session protocol with per-chunk acknowledgement.
- A shared/persistent per-token rate-limit store (ADR 0001 D7 note 7; audit #15).
