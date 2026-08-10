# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.0] — 2026-08-09

First public release. The package is now self-sufficient: the wheel ships its
Alembic migrations, so an installed copy bootstraps its schema with
`tubekit db upgrade` (the package itself is not on PyPI yet — install from
source). The license moves from MIT to FSL-1.1-MIT ahead of publication, and
file-creation permissions are hardened across every entry point.

### Added
- **`tubekit db upgrade` / `tubekit db current`** — schema bootstrap without a
  repo checkout. The Alembic migrations now ship *inside* the package
  (`tubekit/migrations`), so a pip install from a checkout followed by
  `tubekit db upgrade` creates the schema; previously the wheel shipped no
  migrations at all and a pip user could never bootstrap the DB (schema creation is exclusively
  Alembic-driven). The repo `alembic.ini` points at the packaged copy
  (`script_location = tubekit:migrations`), so `alembic upgrade head` keeps
  working from a checkout, the Docker image and CI alike.
- **`py.typed`** — the package is fully typed under `mypy --strict`; consumers
  now actually receive the annotations (PEP 561).
- **PyPI metadata** — classifiers, keywords, and the license declared as a PEP
  639 SPDX expression (`License-Expression: FSL-1.1-MIT`); `LICENSE.md` ships
  in both artifacts. The sdist now excludes internal development files.
- **`docs/runbooks/gcp-setup.md`** — the Google Cloud Console walkthrough the
  other runbooks assumed: project, APIs, consent screen (testing vs production
  and the 7-day refresh-token expiry), the OAuth client type per bootstrap
  flow, and the YouTube compliance-audit private-lock on API uploads.
- **README "Try it in 60 seconds"** — `tubekit compliance test <fixture>` runs
  the full rule registry locally, before any Google credential exists; the
  transcript shown is captured from a real run.
- **`docs/ROADMAP.md`** — a public roadmap.

### Changed
- **License changed from MIT to FSL-1.1-MIT** ahead of the first public
  release (no MIT version was ever published, so no published grant is being
  narrowed). The [Functional Source License](https://fsl.software) keeps the
  code readable, modifiable and freely self-hostable — including commercially,
  for your own channels — while reserving "offer tubekit itself as a competing
  product or service" to the licensor. Every release converts to plain MIT two
  years after its publication date via the license's built-in future grant.
- **`/healthz` reports `oauth_grant_stored` (bool) instead of
  `oauth_valid_until_unix`.** The persisted token store returned `None` for that
  field unconditionally — refresh grants carry no expiry it tracks — so it was
  constant across every channel in every state while five runbooks instructed
  operators to read it: to confirm a bootstrap, to validate a backup restore,
  and to prove a master-key rotation had taken. It was duly read as "never
  bootstrapped" and produced a false operational finding about a server whose
  channels were both working. The replacement answers the question actually
  being asked (is there a credential row?) and can be checked without leaving
  the process; `check_oauth` remains the only honest liveness answer, since it
  performs a real refresh at zero quota and returns the *access* token's expiry.

### Security
- **`cryptography` floor raised to 50.0.0** (was 48.0.1, capped `<49`).
  `pip-audit` flags 48.0.1 with PYSEC-2026-3552/-3553/-3554, fixed upstream in
  49.0.0/50.0.0 — the deliberate major cap that keeps `uv lock --upgrade` from
  crossing a breaking major silently was, by then, pinning the resolver to the
  vulnerable release. New range `>=50.0.0,<51`, adopted via the documented
  cap-raising procedure; the full gate suite passes on the new major.
  Reproduce the check: `uv run --with pip-audit pip-audit`.
- **Every entry point now narrows its file-creation mask to `0o077`.** SQLite
  creates `state.db` (and its `-wal`/`-shm` sidecars, which hold the same rows
  before a checkpoint) with mode `0666` masked by the process umask, and the
  deployed default was `0022` — so the hash-chained audit log and the Fernet
  encrypted OAuth blobs landed `0644` beside a `0600` `master.key`, kept private
  only by the `0750` parent directory. `audit export` and `audit seal` write
  plaintext chain segments the same way, which is why the mask is set in the
  shared `tubekit.process` helper called from the HTTP, stdio *and* CLI entry
  points rather than in a container entrypoint: a Docker-only fix would have
  left the CLI and any non-container deployment untouched.

### Removed
- **Internal planning trees `docs/plans/` and `docs/superpowers/`** (~27k lines
  of build-process execution scripts, six times the size of `src/`, carrying
  local absolute paths and private-tracker references) retired from the public
  tree, along with the dead `src/tubekit/cli/_stubs.py` scaffolding that
  pointed users at the removed plans. `docs/ROADMAP.md` replaces the
  plan-driven roadmap with a shipped / planned / under-exploration view.
- **The adversarial audit reports (`docs/audit/`)** stay internal. Code, tests
  and ADRs still cite their findings by number and date; every cited finding
  is remediated and carries a regression test.
- **`TUBEKIT_OTLP_PROTOCOL` and `TUBEKIT_OTLP_HEADERS`** — both settings
  existed but were never read by the telemetry exporter (it always uses OTLP
  gRPC with no custom headers); removed rather than documented as vapor.

### Fixed
- **The MCP handshake now reports the tubekit-mcp version.**
  `serverInfo.version` previously showed the FastMCP library's own version,
  misleading any client that surfaces or logs it.
- **A fresh install crashed the server on first boot.** When the default
  channels directory (`~/.config/tubekit/channels`) did not exist yet, the
  registry loader treated the missing directory as a TOML file and died with
  `FileNotFoundError` before the server could start. The default location now
  resolves to an empty registry until channel configs exist; an explicit
  `--channels` path must still exist, so a typo never masquerades as zero
  channels.
- **`tubekit auth init-master-key` is idempotent.** Re-running it with an
  existing key now reports and exits 0 instead of failing; the key material is
  never overwritten.
- **The stdio transport wrote its log into the JSON-RPC stream.** Logging
  defaulted to stdout — the fd the MCP protocol owns — so any INFO line
  interleaved with a response frame broke the client's message parse and killed
  the session. Logs now default to stderr for every transport.
- **`audit verify --trust-seals` never checked the seam between the sealed
  segment and the live tail**: the first row after the seal was accepted as a
  blind trust anchor, so a file-level attacker could rewrite the whole unsealed
  tail as a self-consistent chain and verification reported OK. The walk now
  seeds its anchor with the last sealed row's hash. `audit verify-segments`
  also no longer aborts the sweep on a malformed artifact row — the corruption
  is reported against that artifact and later artifacts are still checked.
- **`rotate-master-key` could strand the old key over a re-encrypted table**:
  the key file was promoted only after the per-credential audit writes, any of
  which could fail with the server up (writer lock), and the documented
  rollback then destroyed the only working key material. Promotion now happens
  immediately after the re-encryption commit; a subsequent audit failure exits
  non-zero with an explicit "do NOT restore the old key".
- **A credential the master key cannot decrypt (mismatched `master.key` after a
  restore) surfaced as a raw crypto traceback** (`InvalidToken` → JSON-RPC
  -32603) on every metered request. It is now a typed `precondition_failed`
  naming the real suspect, with the dual remediation: restore the matching key
  first; re-run setup-channel only if it is lost.
- **Idempotency silently died past the 24 h TTL**: expired rows were never
  reaped (`gc_expired` had no caller) and the stale primary key blocked every
  re-store, so a reused key re-uploaded a *second* video — another 1600 units —
  on every retry, forever. `store()` now reaps expired rows inside its own
  write transaction.
- **`videos.insert` is no longer auto-retried.** A transient failure can arrive
  *after* YouTube created the video (a dropped connection eats the final
  response of a completed upload), and the retry restarted the upload from
  byte 0 — a duplicate video with only the second id audited. The one
  non-idempotent mutation surfaces the failure; reads keep their single retry.
- **`/healthz` with a Bearer no longer consumes the token's rate-limit window**
  nor appends an `auth.token_used` row per poll: a 5-second monitor against
  `per_min=30` held the token permanently at its limit (real calls got -32006)
  while the append-only chain grew per poll. Checks still run; only the side
  effects are skipped, and failure outcomes remain audited.
- **`quota_per_day` no longer freezes at whatever the first channel declared**:
  the bucket row now follows the configured limit (a granted quota extension
  reaches the bucket; `units_used` is never clobbered), and charging an
  unseeded bucket raises an actionable contract error instead of a raw
  `NoResultFound`.
- **The HTTP auth gate ran blocking SQLite work on the event loop** — a
  contended writer lock stalled every in-flight request (healthz, SSE streams,
  ingest body reads) for up to `busy_timeout`. The gate, the healthz probe and
  the ingest lookups now run in a worker thread.
- **`compose.prod.yaml` never passed `TUBEKIT_INGEST_UPLOAD_TTL_SECONDS`
  through to the container** — Compose injects nothing it does not name — so
  the brokered-upload window was pinned to the 1-hour default regardless of
  what an operator wrote in `APP_DIR/.env`. The variable is now passed through
  (default unchanged at 3600 s), and a regression gate test over
  `compose.prod.yaml` (`tests/unit/test_compose_prod_env.py`) keeps the next
  exposed Settings knob from being silently dropped the same way.
- **The compose Traefik labels referenced `vpn-only@file` and
  `security-headers@file` middlewares that were defined nowhere** — they live
  in the operator's file-provider config and shipped with nothing — so a
  verbatim follow of the deploy runbook left the router in an error state.
  Runbook §8 now gives a minimal working definition of both, and the compose
  label carries a pointer.
- The deployment guidance for `TUBEKIT_HTTP_FORWARDED_ALLOW_IPS` recommended the
  Docker **bridge subnet**, which defeats the setting's purpose: every container
  on that network resolves inside the CIDR, so any of them could forge
  `X-Forwarded-For` and choose the `client_ip` sealed into the audit chain — on
  the reference deployment that includes the CI runner, which executes arbitrary
  workflow code. `.env.example`, the README table and the deploy runbook now
  specify the proxy's own address, tell the operator to pin it in the proxy's
  compose (Docker otherwise reassigns it from the dynamic pool on reboot, and
  the trust stops matching silently), and give the two commands that verify the
  fix actually took.

## [0.2.0] — 2026-08-01

Fourteen new tools (playlists, a comments inbox and the analytics report
suite) and two hardening sweeps.
The audit trail gained teeth: `audit seal` verifies the chain before sealing it,
rejected authentications leave a row, master-key rotation is attested, and
`audit verify-segments` checks the sealed artefacts against the database.
Two changes alter behaviour operators may depend on — see below.

### Breaking
- **`GET /healthz` no longer returns `channels` to anonymous callers.** The
  endpoint still answers 200 without a credential (container HEALTHCHECKs and
  liveness probes are unaffected), but the per-channel inventory is now
  Bearer-gated. Scripts doing `curl …/healthz | jq '.channels'` must pass
  `-H "Authorization: Bearer …"`, or use `tubekit channels show <alias>` on the
  host, which needs neither a running server nor a token.
- **`upload_video` and `set_thumbnail` reject paths outside `TUBEKIT_INGEST_DIR`
  for HTTP callers.** Where that variable is set, an `http_token` actor's
  `video_path` must now resolve inside it; a client that used to pass an
  arbitrary server path gets a `validation_error` and must stage the file
  through `PUT /ingest/{token}` first. stdio callers are unchanged.

### Added
- Playlist management, seven tools. Reads charge 1 Data-v3 unit and need only
  `youtube.readonly`: `list_playlists` and `list_playlist_items` — the latter
  returns each row's `playlist_item_id`, which is what `remove_from_playlist`
  and `reorder_playlist_item` key off, so neither needs an extra lookup. The
  writes charge 50 units each (Google's published `insert`/`update`/`delete`
  cost) and need `youtube`: `create_playlist` (private by default),
  `update_playlist`, `add_to_playlist`, `remove_from_playlist` and
  `reorder_playlist_item`. `update_playlist` reads the playlist before writing
  and merges: `playlists.update` replaces every part it receives, so a
  title-only patch would otherwise blank the description. Titles are capped at
  150 characters and descriptions at 5000, and neither may contain `<`, `>` or
  U+2028 — limits YouTube documents in its Help pages, not in the API reference.
- Comments inbox, four tools: `get_comments_digest` (4 units per channel
  iterated), `list_comments` (1), `get_comment_thread` (2) and
  `mark_comments_reviewed` (0 — local mirror only, no upstream call).
- Analytics report suite, three tools charging the separate Analytics quota
  bucket: `get_portfolio_report` (3 units per channel — one row per channel
  with period totals, vs-prior deltas and YPP progress, per-channel failures
  isolated), `get_channel_report` (7 — totals, trend series, top videos,
  traffic sources, Shorts/long-form split, revenue or YPP progress, lifetime
  snapshot) and `get_video_report` (5 — per-video deep dive: retention proxy,
  traffic sources, revenue when monetized). All need `yt-analytics.readonly` +
  `youtube.readonly`, plus `yt-analytics-monetary.readonly` for revenue.
- `upload_video` now sends the publication defaults the Data API supports:
  `status.containsSyntheticMedia` (mapped from `metadata.ai_disclosure`, always
  sent explicitly so the Studio "Altered content" question is answered),
  `snippet.defaultLanguage` (previously modeled but never sent), plus new
  optional `metadata` fields `default_audio_language`
  (`snippet.defaultAudioLanguage`), `embeddable` (`status.embeddable`) and
  `license` (`status.license`). Unset fields are omitted from the API body so
  YouTube/channel defaults apply.
- `update_metadata` accepts the same new patch fields.
- Rejected authentications are now audited when the token is *identified*:
  the `revoked`, `expired` and `scope_denied` branches emit an `auth.token_used`
  row before raising, so a probe with a leaked-and-revoked token leaves a trace
  instead of a gap. `outcome` becomes closed vocabulary in the audit contract
  (`ok | revoked | expired | scope_denied`, recorded in ADR D3). Rejections are
  capped at 5 rows per token per minute, and `auth_required`/`auth_invalid` are
  deliberately *not* audited — there is no identified token to attribute them to.
- New `api_not_enabled` error code. A Google API 403 caused by the GCP project
  having the API *disabled* (`accessNotConfigured` on the Data API,
  `SERVICE_DISABLED` in a google.rpc.ErrorInfo) now maps to `api_not_enabled`
  with a `suggestion` + `help_url` console deep-link, instead of masquerading as
  `oauth_channel_expired`. Most visible on the Analytics tools, whose API is
  enabled separately from Data v3.

### Fixed
- A concurrent `PUT /ingest/{token}` no longer destroys the winner's bytes. The
  `.part` file was opened `"wb"` — which truncates — *before* `flock` was
  attempted, so the losing request emptied the file and only then returned its
  409; the winner kept writing from its own offset into a hole-punched file and
  published a blob whose sha256 could only fail. The file is now opened without
  `O_TRUNC`, and what to do with the bytes on disk is decided under the lock.
  New `.part` files are created `0600`.
- An internal error (JSON-RPC `-32603`) was metered as `outcome="ok"` and logged
  nothing. `to_tool_error` re-raises what it cannot map, so the assignment that
  recorded the outcome never ran. Such calls now meter `internal_error` and log
  with a traceback.
- A malformed `day` cell from the Analytics API escaped `get_video_report`
  as a raw `-32603` instead of an `upstream_error` envelope. Reachable on any
  lifetime video report spanning more than 31 days.
- `page_size` is validated in the service layer for every paginated tool, before
  any quota is charged. The playlist tools did not validate it at all — an
  out-of-range value spent its Data-v3 unit to have YouTube return a 400 that
  reached the client disguised as `upstream_error`.
- `get_comments_digest` and `get_comment_thread` now surface the near-exhaustion
  quota warning; the two costliest comment tools were the two that never warned.
- A quota throttle on `upload_video` wrote two contradictory audit rows (a
  service-level one plus the ledger's, with different payloads and different
  attribution). Only the ledger's is written now, and it carries the actor and
  channel it previously recorded as `stdio/local` with a NULL channel.
- A local `TypeError` in our own request-building code was reported as an
  upstream 503 and retried. Building the request now happens outside the block
  that classifies transport failures.
- `tubekit auth revoke-token` with an unknown id printed `revoked …` and exited
  0 while the real token stayed live. It now distinguishes "already revoked"
  (exit 0) from "no such token" (exit 1, stderr).
- A token with `rate_limit_per_min=0` crashed the auth gate with a `ValueError`
  (a 500) instead of denying with `-32006`.
- Tool descriptions match behaviour again: the three reporting tools — the most
  expensive on the `#analytics` bucket — declared their cost only in the module
  docstring, which FastMCP never sends, so clients saw the only three
  descriptions without a price. `api_not_enabled` is now listed in the 18 tools
  that can return it.
- Ingest staging no longer grows without bound: `upload_video` and
  `set_thumbnail` now delete their own source file from `TUBEKIT_INGEST_DIR`
  once the upstream call is confirmed and the result persisted, and report it as
  `ingest_purged` in the success envelope. Age-based `tubekit ingest gc` alone
  kept multi-GB masters for the whole retention window, which filled the VPS
  disk and broke the nightly backup. Deletion is fenced to paths resolving
  strictly inside the ingest dir (`..` traversal and symlink escapes refused,
  `.staging/` left to the ledger), is audited as `ingest.file_purged` including
  skips and failures, and can never fail an upload that already succeeded.
  Opt out with `TUBEKIT_INGEST_PURGE_AFTER_UPLOAD=false`.
- `update_metadata` now preserves `containsSyntheticMedia`, `embeddable` and
  `license` when patching other status fields — `videos.update` replaces the
  whole `status` part, so a privacy-only patch used to blank them.
- Re-consenting a channel (`auth setup-channel` on an existing alias) now takes
  effect without a server restart: the per-channel upstream-client cache is keyed
  by the stored refresh-token fingerprint, so a new grant rebuilds the client
  instead of serving the old access token until the process is bounced.
- `channels show` now prints the **granted** scopes (from the stored credential)
  and the token fingerprint alongside the registry-declared scopes, so a scope
  mismatch after a re-consent is visible instead of misleading.
- A disabled Analytics API no longer surfaces as `oauth_channel_expired`
  (which sent operators re-consenting an already-valid grant); the upstream
  layer reads the `HttpError` `reason` and raises a distinct `ApiNotEnabled`.

### Security
- **`GET /healthz` no longer hands the channel inventory to anonymous callers.**
  It published every managed channel alias plus each OAuth grant's expiry with no
  credential check — on a multi-project server, the identity of every tenant, a
  ready-made dictionary of valid `channel` arguments to probe the auth gate with,
  and the window in which each credential is re-consented. Without a valid Bearer
  the response is now `{version, uptime_seconds, db_status, otlp_reachable,
  channels_configured}`; with one it regains the full D9 payload, narrowed to
  that token's channels. A bad credential **degrades rather than 401s**, so the
  container HEALTHCHECK (status code only) keeps passing. Scope is checked
  against `tubekit.health`, which joins `CHANNELLESS_TOOLS` and now filters its
  own listing by the caller's scope. ADR D9 updated.
- **`upload_video` and `set_thumbnail` no longer open any path on the server for
  an HTTP caller.** A token's scope authorizes a (channel, tool) pair, but
  `video_path` was opened verbatim: a token scoped to one channel and one tool
  could name `/data/master.key`, have the server hash it and ship the bytes to
  YouTube inside `videos.insert`, or probe the filesystem path by path through
  the ENOENT/EACCES/EISDIR wording of the error. When `TUBEKIT_INGEST_DIR` is
  set, an `http_token` caller's path must now resolve inside it (realpath, so
  `..` and planted symlinks do not escape). stdio callers are unchanged — they
  own the process, and an arbitrary local path is the point of that workflow. A
  deployment *without* `TUBEKIT_INGEST_DIR` has no fence; the runbook now says so.
- **Master-key rotation leaves a trail.** `rotate_master_key` contained no
  `append_event` at all while the runbook claimed a per-channel audit trail three
  times. Someone with filesystem access could read `master.key`, exfiltrate every
  refresh token and re-encrypt the table under material they control, with the
  sealed chain staying silent and `audit verify` exiting 0 — indistinguishable
  from "never rotated"; a legitimate rotation was equally unprovable. One
  `oauth.master_key_rotated` row per credential now, appended after the
  transaction commits, carrying `token_fp` + `rows_rotated`. New event type in
  the ADR D3 catalog.
- **The rotated master key is promoted atomically, and the documented rollback no
  longer destroys every credential.** `shutil.copyfile` truncated the live key
  before writing, so a crash left the database under the new key and `master.key`
  holding the old one or a truncated prefix — whereupon the runbook told the
  operator to restore `master.key.bak` (the OLD key) and then delete the only
  copy that could still decrypt. Now an O_EXCL 0600 temporary + fsync +
  `os.replace`. The Rollback section is a decision table keyed on what the
  operator actually saw, and step 4 verifies before deleting anything.
- **Bootstrap persists the scopes Google GRANTED, not the ones requested.** All
  three flows discarded the `scope` response, so a narrowed consent (the user
  unticks a box) was written into the hash-sealed chain as an
  `oauth.token_granted` naming a permission never given — with `channels show`
  echoing it back as `granted_scopes` and the real failure surfacing much later
  as a 403. The flows now return `(refresh_token, granted_scopes)`; a narrowed
  consent fails loudly before anything is persisted. The CLI label is
  `stored_scopes`, since a credential written by an older tubekit still holds the
  requested list.
- **`tubekit audit verify-segments`** (new) reads the sealed `.zst` artifacts back
  and confronts them with the database. `verify` could only compare the database
  with itself — it takes each segment's master hash out of the rows it is
  auditing — so a file-level attacker held both sides, and a swapped-in freshly
  migrated `state.db` verified OK. The new command checks the `.sha256` sidecar,
  recomputes every row hash and the segment master hash, and names any row the
  artifact holds that the database lost or altered. The directory listing drives
  the loop (not the seal events, which a truncated tail could hide), an empty
  directory is a failure, and decompression is genuinely bounded —
  `max_output_size` is ignored for frames that declare their size, which every
  sealed artifact does. `audit seal --out-dir` defaults to `./audit-segments`.
- **The one-time ingest token is redacted from uvicorn's access log.** `PUT
  /ingest/<token>` carries a bearer credential in the URL path, which the default
  access logger wrote verbatim to stdout — up to 30 MB retained by the json-file
  driver and readable with `docker logs` while the token is still live (1 h TTL).
- **uvicorn now trusts a bounded set of proxy headers** via
  `TUBEKIT_HTTP_FORWARDED_ALLOW_IPS` (absent by default). Without it every
  `auth.token_used` row was sealed with Traefik's own IP — one constant for every
  token and caller, so a leaked token could not be traced — and `scope["scheme"]`
  stayed `http`, making `/mcp/` answer 307 to a clear-text `Location`. `*` is
  rejected at load: it would let a caller forge `X-Forwarded-For` and choose the
  audited IP.
- **The idempotent `200` on `PUT /ingest/{token}` writes an audit row.** It burns
  the one-time token exactly like the `201` path but was the only success branch
  leaving no trace, while all three failure branches audited.
- **The ASGI auth gate no longer raises on malformed JSON-RPC fields.** A
  non-object `params`/`arguments` reached `.get` and raised `AttributeError`
  before `authenticate()` ran — a 500 with a full traceback per request, outside
  both the per-token rate limit and the audit chain. `channel` is type-coerced
  too, since it is sealed into the chain as `channel_alias`.
- **`tubekit audit seal` no longer certifies rows nobody checked.** It computed
  the master hash over whatever was in the table at that moment. Downstream this
  inverted the guarantee the chain exists to give: `audit verify --trust-seals`
  *skips* every row up to a seal whose master hash matches, so sealing a
  tampered window and re-verifying printed "OK, 1 row checked", exit 0 — and on
  an append-only table that false seal cannot be withdrawn. Sealing now verifies
  the window first and refuses with `SealIntegrityError`, naming the divergent
  seq, writing neither the event nor the artefact. Sealing an *empty* window is
  refused too (it still records its `to_seq`, permanently blinding the
  verifier). And `verify` no longer reports OK when it checked zero rows and the
  table has rows; a genuinely empty table is still OK. This does not stop
  someone who can write to `state.db` — it stops a legitimate, unprivileged
  command from laundering a corruption it should have refused to look at.
- Audit seal and export artefacts are written `0600` inside a `0700` directory;
  they carry full event payloads and were world-readable at `0644`. Note for
  operators: `state.db` itself is still created with the default mode — set
  `UMask=0077` in the systemd unit and the container entrypoint.
- The ingest `HEAD` probe authenticates before its state gates, so a token's
  state cannot be probed unauthenticated.
- Bumped the transitive `pyasn1` to 0.6.4 in the lockfile, clearing
  PYSEC-2026-3455, PYSEC-2026-3456 and PYSEC-2026-3457. The advisories landed
  after the last release and were failing the blocking `pip-audit` step on every
  branch, which also skipped the test job behind it.
- Bumped `mcp` to `>=1.28.1` (clears CVE-2026-52869, CVE-2026-52870 and
  CVE-2026-59950) and floored the transitive `httplib2` to `>=0.32.0` via a
  `[tool.uv]` constraint (clears PYSEC-2026-3444). Restores a green `pip-audit`
  on `main`.

## [0.1.0] — 2026-06-19

First internal release.

### Added
- MCP server (stdio and HTTP transports) exposing seven YouTube tools:
  `validate_compliance`, `upload_video`, `set_thumbnail`, `update_metadata`,
  `get_video_status`, `get_analytics`, `list_my_videos`, plus a `health` probe.
- `check_oauth` tool: a zero-quota OAuth liveness pre-flight that also echoes the
  resolved `channel_id`, so a consumer can assert channel ownership at zero quota.
- **Brokered media ingest** (no ssh): the `request_ingest_upload` tool plus a
  `PUT`/`HEAD /ingest/{token}` endpoint that streams, sha256-verifies and
  atomically publishes a client blob the server then uploads. Configurable via
  `TUBEKIT_INGEST_UPLOAD_URL_BASE` / `_TTL_SECONDS` / `_MAX_BYTES` /
  `_MAX_PENDING`. See [ADR 0002](docs/adr/0002-ingest-brokered-upload.md). A
  `tubekit ingest gc` command reclaims expired pending blobs.
- Media ingest convention for remote deployments: `TUBEKIT_INGEST_DIR` setting
  and a documented transfer + retention workflow
  (`docs/runbooks/vps-deploy.md`).
- Fernet-encrypted OAuth token store with transactional master-key rotation.
- Tamper-evident, hash-chained audit log (covering actor/channel attribution
  columns) with `tubekit audit verify`.
- Compliance rule registry gating uploads and metadata updates, with
  self-correction suggestions on failure.
- Quota accounting (separate Data and Analytics buckets), per-token rate
  limiting and idempotent uploads. OAuth liveness precedes quota decrement in
  every metered service, so a dead grant never burns quota.
- Opt-in MCP streamable-HTTP **SSE resumability** (`TUBEKIT_HTTP_SSE_RESUMABLE`,
  `_HTTP_SSE_RETRY_INTERVAL_MS`) backed by an in-memory event store, so a dropped
  SSE session can resume via `Last-Event-ID`. Tunable uvicorn knobs for long SSE
  sessions (`TUBEKIT_HTTP_KEEPALIVE_TIMEOUT`, `_HTTP_LIMIT_CONCURRENCY`,
  `_HTTP_GRACEFUL_SHUTDOWN_TIMEOUT`) and a configurable SQLite `busy_timeout`
  (`TUBEKIT_SQLITE_BUSY_TIMEOUT_MS`).
- `tubekit` CLI (auth, channels, quota, compliance, audit, ingest) and Alembic
  migrations for the state schema.
- OpenTelemetry-based structured logging and metrics.
- Continuous integration running ruff, mypy `--strict`, the unit and integration
  suites, and a blocking `pip-audit` dependency vulnerability scan.
- `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md`, a code of conduct,
  issue/PR templates and this changelog.
- ADRs 0001 (design), 0002 (brokered ingest) and 0003 (OAuth-before-quota
  ordering).

### Security
- Docker base images are pinned by `@sha256` digest, security-sensitive
  dependencies carry upper-major caps, and the resolved lockfile is CVE-free.
- OAuth refresh-error messages are normalized to a fixed taxonomy before any
  persistence, so a token-endpoint body can never reach the audit log.
- Unreadable upload paths, invalid idempotency keys and ingest preconditions
  return structured `validation_error` envelopes (with self-correction
  suggestions) instead of leaking raw `OSError`/JSON-RPC internal errors.
- Blocking I/O (full-file sha256, resumable uploads, fsync) is offloaded off the
  event loop, so a large upload never freezes `/healthz` or the auth gate.
- HTTP calls authenticate once at the ASGI gate (no duplicate audit rows or
  split rate-limit windows).
