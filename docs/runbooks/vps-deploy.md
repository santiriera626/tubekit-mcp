# Runbook — Deploy tubekit-mcp on a VPS (centralized HTTP server)

Audience: the server/infra team installing tubekit-mcp on a Linux VPS (any
cloud provider) so that **multiple projects** can use it remotely over
HTTPS. No prior knowledge of the codebase is required — follow the steps in
order.

This deploys the **HTTP transport** (`tubekit-mcp-http`), which is the
multi-tenant mode: one server instance, one encrypted credential store, and a
per-client Bearer token scoped to specific channels and tools (ADR D7/D11).

---

## 1. What gets deployed

```
                          ┌──────────────── VPS ─────────────────┐
  Project A (Claude) ─┐   │  Traefik (TLS)                        │
  Project B (Claude) ─┼──▶│   └─▶ 127.0.0.1:8080 tubekit-mcp-http │
  Project C (Claude) ─┘   │          ├─ state.db   (audit+state)  │
   HTTPS + Bearer tk_…    │          ├─ master.key (Fernet)       │
                          │          └─ channels/*.toml (registry)│
                          └──────────────── YouTube API ──────────┘
```

- **Traefik** terminates TLS and routes the public hostname to the local
  service on loopback. The service itself must **never** be exposed directly —
  the Bearer token travels in the `Authorization` header and requires TLS.
- **`tubekit-mcp-http`** runs as a systemd service bound to `127.0.0.1`.
- Three pieces of on-disk state (all under one directory, backed up together):
  - `state.db` — SQLite: audit hash-chain + quota/idempotency/token tables.
  - `master.key` — Fernet key encrypting the OAuth refresh tokens at rest.
  - `channels/*.toml` — static registry mapping channel aliases → config.

---

## 2. Prerequisites

### On the VPS
- Linux x86_64 or ARM64.
- **Python ≥ 3.11**.
- `git`, `curl`.
- [`uv`](https://docs.astral.sh/uv/) (installs deps + entry points):
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- Traefik already running as the reverse proxy (or substitute Caddy/nginx —
  see §7 notes).
- A DNS hostname pointing at the VPS, e.g. `tubekit.example.dev`.

### From the project owner — request these before starting
1. **`client_secret.json`** — Google Cloud OAuth client of type *Desktop app*,
   from a GCP project with *YouTube Data API v3* (and *YouTube Analytics API*
   if analytics is used) enabled.
2. **Channel registry data** for each channel to serve: alias, `channel_id`
   (starts with `UC`), `gcp_project_id`, daily quota, and OAuth scopes.
3. The **list of projects/clients** that will connect (one Bearer token each)
   and, per client, which channels and tools it may use.

---

## 3. Install

Run as a dedicated unprivileged user (create one if needed):

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin tubekit
sudo -u tubekit -i

git clone https://github.com/santiriera626/tubekit-mcp.git ~/tubekit-mcp
cd ~/tubekit-mcp
uv sync --all-extras          # creates .venv with tubekit / tubekit-mcp-* binaries
```

The entry points now live at `~/tubekit-mcp/.venv/bin/{tubekit,tubekit-mcp-http}`.

Pick a state directory owned by the service user:

```bash
mkdir -p ~/.local/state/tubekit ~/.config/tubekit/channels
```

Throughout this runbook the state lives at:
- DB:        `~/.local/state/tubekit/state.db`
- Key:       `~/.local/state/tubekit/master.key`
- Registry:  `~/.config/tubekit/channels/`   (default location)

Export these for the manual setup steps in §4–§6 (systemd sets them itself):

```bash
export TUBEKIT_STATE_DB_PATH=~/.local/state/tubekit/state.db
export TUBEKIT_MASTER_KEY_PATH=~/.local/state/tubekit/master.key
```

---

## 4. Initialize state

```bash
cd ~/tubekit-mcp
TUBEKIT_STATE_DB_PATH=$TUBEKIT_STATE_DB_PATH .venv/bin/alembic upgrade head   # builds the schema
.venv/bin/tubekit auth init-master-key                                        # writes master.key (mode 0600)
```

`init-master-key` is idempotent: it will not overwrite an existing key.

---

## 5. Define the channel registry

The HTTP server **requires** a channel registry; it will not start without one.
Create one TOML table per channel under `~/.config/tubekit/channels/`. The table
name is the alias.

`~/.config/tubekit/channels/channels.toml`:

```toml
[mychannel]
channel_id     = "UCxxxxxxxxxxxxxxxxxxxxxx"   # the real YouTube channel id (starts with UC)
gcp_project_id = "my-gcp-project"
quota_per_day  = 10000                        # YouTube Data v3 daily units
oauth_scopes   = [
  "https://www.googleapis.com/auth/youtube.upload",
  "https://www.googleapis.com/auth/youtube",
  "https://www.googleapis.com/auth/youtube.readonly",
  "https://www.googleapis.com/auth/yt-analytics.readonly",
]
```

| Field | Required | Notes |
|-------|----------|-------|
| `channel_id` | yes | Must start with `UC`. |
| `gcp_project_id` | yes | Determines the physical quota bucket. |
| `quota_per_day` | no (default 10000) | Logical per-channel daily quota. |
| `oauth_scopes` | no (default empty) | Scopes granted during bootstrap; include every scope the tools you expose need (see the tool table in `README.md`). |

Alias rules: lowercase, `[a-z0-9_-]`, max 32 chars.

---

## 6. Bootstrap OAuth per channel (headless)

The VPS has no browser, so use a **headless** flow. The alias is a positional
argument; `--channel-id`, `--gcp-project` and `--scopes` are required and must
match the registry entry from §5. Run once per channel, with
`client_secret.json` present on the box (it is read once and never persisted):

```bash
cd ~/tubekit-mcp
.venv/bin/tubekit auth setup-channel mychannel \
  --channel-id UCxxxxxxxxxxxxxxxxxxxxxx \
  --gcp-project my-gcp-project \
  --client-secrets /path/to/client_secret.json \
  --scopes youtube.upload,youtube.readonly \
  --device-code
# -> "To authorize, visit https://www.google.com/device and enter code: ABCD-EFGH"
```

Open that URL on any device, sign in with the **channel's Google account**, and
approve. The refresh token is stored Fernet-encrypted in `state.db`; the CLI
prints only a fingerprint, never the token.

> **Brand channels need `--web`, not `--device-code`.** The device-code consent
> screen does not surface Google's Brand Account chooser, so for a brand channel
> a device-code grant resolves to the signing-in personal account and
> `channels.list?mine=true` returns 0 channels — the stored token is useless.
> Use the web flow (manual code paste, no local listener) instead:
>
> ```bash
> .venv/bin/tubekit auth setup-channel mychannel \
>   --channel-id UCxxxxxxxxxxxxxxxxxxxxxx \
>   --gcp-project my-gcp-project \
>   --client-secrets /path/to/client_secret.json \
>   --scopes youtube.upload,youtube.readonly \
>   --web
> # prints a consent URL; open it, pick the BRAND account, authorize,
> # then paste back the code or the http://localhost/?code=... redirect URL
> ```
>
> `--web` and `--device-code` are mutually exclusive. Both reuse the same
> Desktop app client. See `oauth-bootstrap.md` for the full flow comparison.

Verify:

```bash
# Confirm the registry resolves the channel AND the stored grant decrypts:
# `stored_scopes` + `token_fp` mean the credential was written and reads back
# under the live master key. "(no stored grant …)" means the bootstrap did not
# land. This needs no running server and no Bearer, so it works here — before
# §9 has issued any token.
.venv/bin/tubekit channels show mychannel --channels-dir ~/.config/tubekit/channels
```

`GET /healthz` reports `oauth_grant_stored` per channel — whether a
credential row exists, not whether it still refreshes. That detail requires a
Bearer whose scope covers the channel (§9); anonymously the endpoint returns
liveness only:

```bash
curl -s -H "Authorization: Bearer $TUBEKIT_ADMIN_TOKEN" \
  http://127.0.0.1:8080/healthz | jq '.channels'
```

Delete `client_secret.json` from the VPS once all channels are bootstrapped.

---

## 7. Run as a systemd service

`/etc/systemd/system/tubekit-mcp.service`:

```ini
[Unit]
Description=tubekit-mcp HTTP server
After=network-online.target
Wants=network-online.target

[Service]
User=tubekit
Group=tubekit
WorkingDirectory=/home/tubekit/tubekit-mcp
Environment=TUBEKIT_STATE_DB_PATH=/home/tubekit/.local/state/tubekit/state.db
Environment=TUBEKIT_MASTER_KEY_PATH=/home/tubekit/.local/state/tubekit/master.key
# Optional telemetry — point at your OTLP collector or leave unset:
# Environment=TUBEKIT_OTLP_ENDPOINT=http://127.0.0.1:4317
# Optional HTTP tuning — raise the keepalive to ≥ the Traefik idle timeout so
# long SSE sessions are not dropped by uvicorn (see §8):
# Environment=TUBEKIT_HTTP_KEEPALIVE_TIMEOUT=120
ExecStart=/home/tubekit/tubekit-mcp/.venv/bin/tubekit-mcp-http --host 127.0.0.1 --port 8080
Restart=always
RestartSec=2

# Hardening
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/home/tubekit/.local/state/tubekit
PrivateTmp=true

[Install]
WantedBy=multi-user.target
```

> The default channel registry path is `~/.config/tubekit/channels` (resolved
> for the `tubekit` user). To use a non-default path, append
> `--channels /abs/path` to `ExecStart`. With `ProtectHome=read-only` the
> registry stays readable; only the state dir is writable.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now tubekit-mcp
sudo systemctl status tubekit-mcp
curl -s http://127.0.0.1:8080/healthz        # expect HTTP 200 + liveness JSON
```

---

## 8. Expose via Traefik (TLS)

Route the public hostname to `127.0.0.1:8080`. The MCP endpoint is `POST /mcp/`
and the liveness probe is `GET /healthz` — reachable without a credential, but
anonymously it returns liveness only; the channel inventory needs a Bearer.

> **Docker prod deployments: the hostname is host-specific config.**
> `compose.prod.yaml` interpolates `${TUBEKIT_PUBLIC_HOST}` into the Traefik
> `Host()` rule and `TUBEKIT_INGEST_UPLOAD_URL_BASE`, and **fails closed** if it
> is unset. Create `APP_DIR/.env` once on the server:
>
> ```bash
> echo "TUBEKIT_PUBLIC_HOST=tubekit.example.dev" > /opt/tubekit-mcp/.env
> ```
>
> The deploy's `rsync --exclude='.env'` both skips and protects this file, so it
> survives every deploy. Never commit the real hostname to the (public) repo.

Traefik dynamic config (file provider) — adjust to your existing setup:

```yaml
http:
  routers:
    tubekit:
      rule: "Host(`tubekit.example.dev`)"
      entryPoints: ["websecure"]
      service: tubekit
      tls:
        certResolver: letsencrypt
  services:
    tubekit:
      loadBalancer:
        servers:
          - url: "http://127.0.0.1:8080"
```

> **The `vpn-only@file` / `security-headers@file` middlewares are yours to
> provide.** `compose.prod.yaml`'s router labels reference them, but they are
> Traefik *file-provider* config that lives with your proxy, not in this repo —
> following the labels verbatim without defining them leaves the router in an
> error state. Either trim the `middlewares=` label, or define something like:
>
> ```yaml
> http:
>   middlewares:
>     vpn-only:            # restrict to your VPN / trusted CIDR
>       ipAllowList:
>         sourceRange: ["10.0.0.0/24"]
>     security-headers:
>       headers:
>         stsSeconds: 31536000
>         stsIncludeSubdomains: true
>         contentTypeNosniff: true
>         frameDeny: true
> ```
>
> The reference deployment keeps the MCP endpoint VPN-only and lets `/healthz`
> ride the same restriction; adjust to your threat model.

> **Access logs and the brokered upload token.** `PUT /ingest/<token>` carries a
> one-time credential *in the URL path*, so anything logging request lines
> records it in clear while it is still valid (default TTL one hour). tubekit
> redacts it from uvicorn's own access log — `PUT /ingest/<redacted>` — but the
> proxy sees the same path. If Traefik's `accessLog` is enabled, drop the field
> or the route:
>
> ```yaml
> accessLog:
>   fields:
>     names:
>       RequestPath: drop      # or keep, and restrict who can read the log
> ```
>
> A Bearer is required alongside the path token, so a leaked log line is a loss
> of defence in depth rather than a direct compromise — but it defeats the point
> of the token being single-use.

> **Streaming:** the MCP transport may return `text/event-stream`. Do not enable
> response buffering / aggressive caching on this route. Traefik passes streams
> through by default; on nginx set `proxy_buffering off;` and a long
> `proxy_read_timeout`.

> **Trust the proxy's forwarded headers — required behind Traefik.** uvicorn
> trusts `X-Forwarded-*` only from `127.0.0.1` by default, and Traefik reaches
> the container from a Docker bridge address, so by default the headers are
> **discarded**. Two things break together: every `auth.token_used` row in the
> audit chain is sealed with Traefik's own IP — one constant for every token and
> every caller, so a leaked token cannot be traced to a source — and
> `scope["scheme"]` stays `http`, so `POST /mcp/` answers `307` to a plain-`http`
> `Location` (HSTS covers it at the edge; the design does not). Trust **the
> proxy's own address**, and pin that address so it cannot move:
>
> ```bash
> # 1. Read Traefik's address on the shared network
> docker inspect traefik \
>   -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}'   # e.g. 172.19.0.5
>
> # 2. Pin it, or Docker reassigns from the dynamic pool on the next reboot.
> #    In the proxy's compose, under its entry for the shared network:
> #      networks:
> #        traefik-public:
> #          ipv4_address: 172.19.0.5
>
> # 3. Persist the trust in APP_DIR/.env and recreate the container
> echo "TUBEKIT_HTTP_FORWARDED_ALLOW_IPS=172.19.0.5" >> /opt/tubekit-mcp/.env
> docker compose -f compose.prod.yaml up -d tubekit
> # systemd (non-Docker): Environment=TUBEKIT_HTTP_FORWARDED_ALLOW_IPS=127.0.0.1
> ```
>
> **Do not use the bridge subnet.** `172.19.0.0/16` is the obvious value and it
> is wrong: every container on that network resolves inside it, so trusting the
> CIDR lets any of them forge `X-Forwarded-For` and pick the `client_ip` sealed
> into the audit chain. On a typical deployment several unrelated containers
> share `traefik-public`, and one of them may be a CI runner, which executes
> whatever a workflow tells it to. A single address is both tighter and no
> harder to maintain once pinned.
>
> **Never set it to `*`.** uvicorn walks `X-Forwarded-For` from the right and
> returns the first host *not* trusted; with a single trusted address that is the
> peer Traefik observed and a caller cannot forge it, but with `*` it returns the
> leftmost entry, which the caller writes verbatim — anyone could then stamp
> audit rows with an IP of their choosing. `Settings` refuses `*` at load, so a
> server configured that way fails to start rather than silently lying.
>
> **Verify both symptoms are gone** (not just that the container restarted):
>
> ```bash
> curl -sD - -o /dev/null -X POST https://<host>/mcp/ | grep -i ^location
> #   expect https://…  — an http:// Location means the headers are still dropped
> docker logs tubekit --tail 20 | grep POST
> #   expect the CALLER's address, not Traefik's
> ```
>
> Confirm after restart (the `Location` must be `https://`):
>
> ```bash
> curl -sD- -o/dev/null -X POST https://tubekit.example.dev/mcp/ | grep -i location
> ```

> **Idle timeouts:** long SSE/streamable-HTTP sessions are dropped if either the
> proxy or uvicorn closes an idle connection first. uvicorn's keepalive is
> configurable via `TUBEKIT_HTTP_KEEPALIVE_TIMEOUT` (seconds, default 5); raise
> it and keep it **≥** the proxy's idle/read timeout so the proxy, not uvicorn,
> governs the connection. Optional `TUBEKIT_HTTP_LIMIT_CONCURRENCY` and
> `TUBEKIT_HTTP_GRACEFUL_SHUTDOWN_TIMEOUT` bound in-flight requests and the
> shutdown drain window.

Verify end-to-end (no token yet → must be rejected, which proves auth works):

```bash
curl -s https://tubekit.example.dev/healthz                       # HTTP 200
curl -s -X POST https://tubekit.example.dev/mcp/ \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_my_videos","arguments":{"channel":"mychannel"}}}'
# expect: {"jsonrpc":"2.0","id":1,"error":{"code":-32001,"message":"Authorization: Bearer token required",...}}
```

---

## 9. Issue one Bearer token per project/client

For each project that will connect, issue a scoped token (the plain value is
printed **once** — capture it and hand it to that project securely):

```bash
.venv/bin/tubekit auth issue \
  --name project-web \
  --channels mychannel \
  --tools "*" \
  --rate-limit-per-min 30 \
  --rate-limit-per-day 5000
```

- `--channels` / `--tools` accept a comma list or `*`. Scope is **AND**: the
  call must match an allowed channel **and** an allowed tool.
- Tool names: `validate_compliance, upload_video, set_thumbnail,
  update_metadata, get_video_status, get_analytics, list_my_videos`.
- Manage tokens later with `tubekit auth list | show | revoke | rotate`.
  Revoking a token disables exactly that client without touching the rest.

### Connecting a project (client side, done by each project's owner)

Claude Code:
```bash
claude mcp add --transport http tubekit https://tubekit.example.dev/mcp/ \
  --header "Authorization: Bearer tk_xxx"
```

Or in the client's MCP config JSON:
```json
{
  "mcpServers": {
    "tubekit": {
      "type": "http",
      "url": "https://tubekit.example.dev/mcp/",
      "headers": { "Authorization": "Bearer tk_xxx" }
    }
  }
}
```

---

## 10. Media ingest for `upload_video`

`upload_video(video_path)` opens the file on the **server's** filesystem. The
MCP clients run on other machines, so a client-local path can never resolve —
the server returns `validation_error` with a `suggestion` explaining this
convention. Media must reach the server first, by **either**:

1. **Brokered HTTP upload (no ssh)** — `request_ingest_upload` issues a one-time
   PUT URL the agent uploads to over HTTP; tubekit verifies sha256 and publishes
   the file. This is the default path for MCP clients (see *Brokered upload*
   below).
2. **rsync/scp fallback** — for clients that already hold ssh to the VPS.

### Server side (Docker prod deployment)

> **Migrations are applied automatically.** The deploy procedure
> runs `alembic upgrade head` in a one-off
> container **before** recreating the service, so a release that ships a new
> migration no longer needs the manual §4 step. The order is fail-closed: if the
> migration fails, the deploy aborts and the old container keeps serving rather
> than booting the new image against an un-migrated DB.

`compose.prod.yaml` mounts a host drop zone **read-write** at `/ingest`,
advertises it via `TUBEKIT_INGEST_DIR=/ingest` (drives the self-correction
`suggestion`), and — when `TUBEKIT_INGEST_UPLOAD_URL_BASE` is set — enables the
brokered `PUT /ingest/<token>` endpoint. Create the directory once:

```bash
sudo mkdir -p /opt/tubekit-ingest
sudo chown <container-uid>: /opt/tubekit-ingest   # the container's runtime user must create/replace files here
sudo chmod 775 /opt/tubekit-ingest                # writable by container + rsync transfer user
```

> The mount is **read-write** (it was `:ro` before brokering): the endpoint
> streams uploads into `/ingest/.staging/<token>.part`, verifies size + sha256,
> then `os.replace`s the verified file into `/ingest/<file>` — an atomic publish
> that requires staging and drop zone on the **same** writable mount. The `:ro`
> invariant ("the server never mutates media") is incompatible with brokering and
> was dropped deliberately. Ownership must let the container's runtime user
> create and replace files; an rsync transfer user (fallback path) needs write too.

> **The ingest directory is also the read fence for HTTP callers.** When
> `TUBEKIT_INGEST_DIR` is set, `upload_video` and `set_thumbnail` refuse a
> `video_path`/`thumbnail_path` that does not resolve inside it — with
> `validation_error`, the same envelope an unreadable path already returned.
> Without it, a Bearer token scoped to one channel and one tool could name
> `/data/master.key` or `/data/state.db` and have the server hash and ship it;
> the scope authorizes a channel and a tool, never a path. Containment is decided
> on the realpath, so `..` and symlinks planted in the drop zone do not escape.
>
> Local stdio callers are unaffected: they already own the process, and uploading
> from an arbitrary path on their own disk is the point of that workflow.
>
> **A deployment without `TUBEKIT_INGEST_DIR` has no fence at all** — there is no
> boundary to draw, so none is enforced. On such a host an HTTP token is
> equivalent to read access to the server's filesystem. Set the variable.

> The drop zone is deliberately a **sibling** of `/opt/tubekit`, not nested
> inside it: nesting would re-expose the media through the existing
> `/opt/tubekit:/data` mount and pull transient multi-GB files into the restic
> backup of `/opt/tubekit`. This restic exclusion is **unchanged** by the rw flip.

### Brokered upload (no ssh)

```text
1. request_ingest_upload(channel, filename, size_bytes, sha256)  -> upload_url + curl
2. curl -fSs -T file.mp4 -H "Authorization: Bearer $TUBEKIT_TOKEN" <upload_url>
   # resume after a drop (the server keeps the partial .part):
   #   off=$(curl -fsI -H "Authorization: Bearer $TUBEKIT_TOKEN" <upload_url> \
   #          | awk 'tolower($1)=="x-ingest-offset:"{print $2}' | tr -d '\r')
   #   curl -fSs -H "Authorization: Bearer $TUBEKIT_TOKEN" \
   #        -H "Content-Range: bytes ${off}-$((SIZE-1))/${SIZE}" \
   #        --data-binary @<(tail -c +$((off+1)) file.mp4) <upload_url>
3. upload_video(channel, <video_path>, ...)  -> ok:true
```

The one-time token is short-lived (`TUBEKIT_INGEST_UPLOAD_TTL_SECONDS`, default
1 h) and single-use: a verified completion consumes it (an atomic claim, so two
concurrent PUTs can't both consume it). The same per-project Bearer used for MCP
authenticates the PUT (scoped to the channel + `request_ingest_upload`).

Two distinct retry cases — don't conflate them:
- **Interrupted transfer (HTTP 202):** the server keeps the partial `.part`;
  resume from `X-Ingest-Offset` with `Content-Range` (the recipe above).
- **sha256 mismatch (HTTP 422):** the staged bytes are **deleted**; the token
  stays `pending` but the next attempt is a **full re-upload from byte 0**, not a
  resume (the bytes on the wire didn't match the hash declared at issuance).
A present-but-malformed `Content-Range` is rejected with `416` (it never silently
restarts a multi-GB upload).

For non-Docker (systemd) installs, any directory readable by the `tubekit`
user works: set `TUBEKIT_INGEST_DIR` to its path in the unit's `Environment=`
(mind `ProtectSystem=strict` — list it in `ReadOnlyPaths=` if outside home).

### Client side — rsync fallback (each project)

For clients with ssh, transfer the file over the VPN, then call the tool with
the **in-container** path:

```bash
rsync -av --chmod=F644 --progress demo_video.mp4 <vps>:/opt/tubekit-ingest/
# then, via MCP:
#   upload_video(channel="alpha", video_path="/ingest/demo_video.mp4", ...)
```

> `--chmod=F644` matters: plain `rsync -av` preserves the source file's mode, so
> a `600` source lands unreadable by the container user and surfaces as a
> misleading "transfer the file first" `validation_error` (EACCES, not ENOENT).

Retrying after a failed/aborted attempt with the **same `idempotency_key`** is
safe (D6): a completed upload replays the cached result instead of re-uploading.

### Retention

Ingest files are transient — YouTube holds the canonical copy after upload.
Three mechanisms, in order of when they act:

- **Purge on success (primary).** `upload_video` and `set_thumbnail` delete their
  own source file from the ingest dir as soon as the upstream call is confirmed
  and the result is persisted. This is what keeps multi-GB masters from holding
  the disk for a whole retention window — the failure mode that filled the VPS
  and broke the nightly backup. Only paths that resolve *inside*
  `TUBEKIT_INGEST_DIR` are touched (never `.staging/`, never a symlink escape),
  every outcome is audited as `ingest.file_purged`, and a purge failure never
  turns a successful upload into an error. Disable with
  `TUBEKIT_INGEST_PURGE_AFTER_UPLOAD=false`.
- rsync-fallback clients SHOULD delete their file from `/opt/tubekit-ingest/`
  after a confirmed `ok:true` upload (they already have ssh for the transfer).
  Brokered-upload clients have no ssh, so the host timer below is their cleanup.
- A daily timer (the **backstop** for orphans, abandoned transfers and files
  dropped by rsync but never uploaded) runs **`tubekit ingest gc --apply`**,
  which prunes published
  media older than the retention window (`--retention-days`, default 14) **and**
  abandoned `/ingest/.staging/*.part` files. Unlike a blunt `find -mtime`, the
  command is **ledger-aware**: it keeps the `.part` of a still-pending,
  not-yet-expired token (a live resumable upload) regardless of its age, and
  prunes `.part` files whose token is unknown, expired, or already completed.
  Run it once without `--apply` to preview (dry-run is the default).

```ini
# /etc/systemd/system/tubekit-ingest-clean.service
[Unit]
Description=Prune tubekit ingest media + stale staging (ledger-aware)

[Service]
Type=oneshot
# APP_DIR holds compose.prod.yaml (the directory the deploy rsyncs to).
WorkingDirectory=/opt/tubekit-mcp
ExecStart=/usr/bin/docker compose -f compose.prod.yaml --profile cli run --rm -T -u tubekit tubekit-cli ingest gc --apply
```

```ini
# /etc/systemd/system/tubekit-ingest-clean.timer
[Unit]
Description=Daily tubekit ingest prune

[Timer]
OnCalendar=daily
Persistent=true

[Install]
WantedBy=timers.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now tubekit-ingest-clean.timer
```

---

## 11. Backups (critical)

`state.db` and `master.key` must be backed up **together** — one without the
other is useless. Losing the pair means re-running the OAuth bootstrap (§6) for
every channel. See `state-db-backup.md` for the snapshot procedure (back up the
SQLite file with its WAL, or use the documented online-backup approach).

```bash
# minimal example — stop briefly or use SQLite online backup from state-db-backup.md
tar czf tubekit-state-$(date +%F).tgz \
  ~/.local/state/tubekit/state.db ~/.local/state/tubekit/master.key
```

---

## 12. Routine operations

| Task | Command (run as `tubekit` user, in the repo) | Runbook |
|------|----------------------------------------------|---------|
| Add a channel | edit `channels/*.toml`, then §6 bootstrap, then `systemctl restart tubekit-mcp` | this doc |
| New project token | `tubekit auth issue …` | §9 |
| Revoke a client | `tubekit auth revoke <token-id>` | §9 |
| Verify audit chain | `tubekit audit verify` (exit 0 = intact) | `audit-verify.md` |
| Rotate master key | `tubekit auth rotate-master-key …` (atomic re-encrypt) | `master-key-rotation.md` |
| Re-bootstrap a channel | re-run §6 (updates the row, keeps audit history) | `oauth-bootstrap.md` |

> **Running a CLI one-off against the live deployment.** Use the dedicated
> `tubekit-cli` compose service (entrypoint `tubekit`, same `/data` mount, no
> Traefik labels, `profiles: [cli]` so it never starts with `up -d`):
> ```bash
> cd /opt/tubekit-mcp   # APP_DIR (holds compose.prod.yaml)
> docker compose -f compose.prod.yaml --profile cli run --rm tubekit-cli audit verify
> ```
> Or exec inside the already-running server: `docker exec tubekit tubekit audit verify`.
> **Do NOT** `docker compose run --rm tubekit …`: a one-off on the `tubekit`
> service inherits its Traefik router labels and registers a phantom backend for
> the ephemeral's lifetime, causing intermittent `ECONNRESET` at the gateway
>.

---

## 13. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| Service exits with `FileNotFoundError: …/.config/tubekit/channels` | No channel registry. Create it (§5) or pass `--channels`. |
| `/healthz` ok but every `tools/call` returns `-32001..-32006` | `-32001` no/invalid header · `-32002` bad token · `-32003` revoked · `-32004` expired · `-32005` channel/tool out of scope · `-32006` rate-limited. |
| `/healthz` has no `channels` key at all | Expected without a credential: the inventory is Bearer-gated. Re-run with `-H "Authorization: Bearer …"`, or use `tubekit channels show <alias>` on the host. |
| `oauth_grant_stored: false` in an authenticated `/healthz` for a channel | No credential row — that channel was never bootstrapped, or its grant was revoked. Run §6. |
| A channel is bootstrapped but tools still fail auth | `oauth_grant_stored` only says a row exists. Call `check_oauth` (zero quota, real refresh) for the truth: `oauth_ok` plus the access token's `valid_until_unix`. |
| `db_status` not `ok` in `/healthz` | DB unreachable or migration not applied — re-run §4. |
| Tool returns `oauth_channel_expired` | Refresh token revoked upstream (Google) — re-bootstrap (§6). |
| `upload_video` returns `validation_error` "video_path is not readable on the server" | The path is client-local or the transfer didn't happen. Follow §10: transfer the file to the ingest drop zone and retry with `/ingest/<file>` (same `idempotency_key` is safe). |

---

## 14. Delivery checklist

- [ ] `uv sync` complete; entry points present.
- [ ] `alembic upgrade head` applied; `master.key` exists (mode 0600).
- [ ] Channel registry TOML in place for every channel.
- [ ] OAuth bootstrapped for every channel (`tubekit channels show <alias>`
      prints `stored_scopes` + `token_fp`; an authenticated `GET /healthz`
      reports `oauth_grant_stored: true`). To confirm the grant still *works*,
      call `check_oauth` — zero quota, and the only check that refreshes.
- [ ] `client_secret.json` deleted from the VPS.
- [ ] systemd service enabled, `running`, `/healthz` returns 200 on loopback.
- [ ] Traefik routes the hostname over TLS; public `/healthz` returns 200.
- [ ] Unauthenticated `tools/call` returns `-32001` over HTTPS.
- [ ] One scoped Bearer token issued per project and delivered securely.
- [ ] `state.db` + `master.key` backup job configured.
- [ ] Ingest drop zone created (`/opt/tubekit-ingest`), mounted **read-write**
      at `/ingest`, writable by the container's runtime user, `TUBEKIT_INGEST_DIR`
      + `TUBEKIT_INGEST_UPLOAD_URL_BASE` set, cleanup timer enabled (§10).
