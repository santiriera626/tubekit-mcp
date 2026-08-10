# ADR 0001 — tubekit-mcp: Architecture & Design

**Status:** Accepted
**Date:** 2026-05-28
**Authors:** sriera
**Supersedes:** —

---

## 1. Context

### 1.1 What tubekit-mcp is

`tubekit-mcp` is a Model Context Protocol (MCP) server that exposes the YouTube
publishing, analytics, and creator-insight surface as **typed, audited, retry-safe
tools** consumable by LLM agents.

It exists to give agent-driven YouTube automation a compliance-aware,
auditable publishing layer: uploads are validated against platform policy,
logged for audit, and retried safely before they ever reach a real channel.

### 1.2 Primary consumer

The first consumer is a private downstream automation project that uploads to
YouTube at volume. Two derived requirements from that consumer drive
`tubekit-mcp`'s design: uploads must pass compliance validation before
publish, and AI-disclosure metadata is mandatory on every upload.
`tubekit-mcp` is the place those requirements are enforced.

### 1.3 Constraints

| Constraint | Value |
|---|---|
| Language / runtime | Python 3.11+ |
| MCP framework | FastMCP (`fastmcp` package, `~=3.3`) — rationale in D10 |
| Project manager | `uv` |
| YouTube SDK | `google-api-python-client` (pinned major, see Open Question §6.4) |
| Schemas | Pydantic v2 |
| Logging | `structlog` |
| Observability | OpenTelemetry (traces + metrics), structlog for logs with trace correlation |
| Tests | `pytest`, integration tests must hit a real SQLite + mocked YouTube (`httpx-mock`/`responses`) |
| Deployment | A small cloud VM behind Traefik |
| Transports | stdio (local use) **and** HTTP/SSE (remote, TLS + Bearer) — see D11 |
| Multi-tenant | Multiple YouTube channels per server, isolated refresh tokens |

### 1.4 Production-grade differentiators (non-negotiable)

These five properties are what separates `tubekit-mcp` from a "wrapper that
calls `youtube.upload()`":

1. **Compliance-aware** — `validate_compliance` returns a structured
   `ComplianceReport`, not a boolean. Designed so an LLM client can read the
   violations and self-correct its input.
2. **Persistent audit log** — append-only, hash-chained, includes uploaded file
   `sha256`, metadata, timestamp, calling agent identity. Cryptographically
   verifiable by `tubekit audit verify`.
3. **Idempotency via dedup keys** — every retryable mutating tool is safe
   under retry.
4. **Internal rate limiting** — respects YouTube Data API v3 quota (10,000
   units/day default per GCP project), Analytics API quota (50,000 req/day)
   independently. Per-channel logical buckets that share a physical bucket per
   GCP project. Hard fail with structured `QuotaExceededError` so the LLM can
   decide.
5. **OpenTelemetry traces + metrics** — every tool call is a span;
   counters/gauges/histograms exported via OTLP (optional collector).

---

## 2. Decisions

> Decision style: each decision restates the problem, picks an option, lists
> the non-negotiable details that must survive into implementation, and (where
> relevant) what was rejected and why.

### D1 — Channel addressing: explicit alias parameter

**Problem.** How does the LLM/agent client tell a tool which YouTube channel
to operate on?

**Decision.** Every state-changing tool accepts an explicit
`channel: str` parameter holding a human-readable alias (e.g. `"alpha"`,
`"beta"`). At server boot, a `channels/` registry resolves each alias to a
`ChannelConfig` (immutable `channel_id`, `gcp_project_id`, OAuth scopes,
quota_per_day). The same client session can fan out to multiple channels.

**Non-negotiables**

- Both `channel_alias` (mutable) **and** `channel_id` (immutable, YouTube's
  `UCxxx`) are persisted in every audit-log row and emitted as
  OpenTelemetry span attributes (`tubekit.channel.alias`,
  `tubekit.channel.id`). Renaming an alias never invalidates historical
  records.
- Unknown alias returns `validation_error` whose `details.suggestion` lists
  the closest known aliases by Levenshtein distance ≤ 2. UX-before-error.
- `channels/` registry file is loaded once at startup. Hot reload is out of
  scope for MVP.

**Rejected**

- *Channel ID directly* — unreadable in traces, the LLM has to memorize
  `UCxxx`.
- *Implicit from Bearer token / session* — breaks the "single agent
  orchestrates multiple channels in one session" use case, and stdio mode
  would need a second disambiguator (env var) anyway.

---

### D2 — TokenStore: abstract interface, two backends (+ one deferred)

**Problem.** Refresh tokens are the long-lived secret. They must work the
same way for local-stdio development and remote-HTTP production, and they
must be inspectable, rotatable, and revocable.

**Decision.** Define a `TokenStore` Protocol. **Two implementations ship**
today (`SqliteFernetTokenStore`, `InMemoryTokenStore`); a third
(`OracleVaultTokenStore`) is **deferred to v1.1** — the Protocol is defined but
no implementation file exists, so selecting it raises `NotImplementedError`
(never a late `ModuleNotFoundError`). Selected at boot by `TUBEKIT_TOKEN_BACKEND`.

| Backend | Ships? | Default? | When |
|---|---|---|---|
| `SqliteFernetTokenStore` | yes | yes | local stdio + initial Oracle prod |
| `InMemoryTokenStore` | yes | no | tests only |
| `OracleVaultTokenStore` | **deferred (v1.1)** | no | hardened prod, "defense in depth" hardened variant |

**Schema** (in the shared `state.db` SQLite file, same DB as audit log):

```sql
CREATE TABLE oauth_credentials (
    channel_alias       TEXT PRIMARY KEY,
    channel_id          TEXT NOT NULL,
    gcp_project_id      TEXT NOT NULL,
    encrypted_refresh_token BLOB NOT NULL,  -- Fernet(refresh_token)
    encrypted_token_fp  TEXT NOT NULL,      -- sha256(refresh_token)[:8] for audit
    scopes              TEXT NOT NULL,       -- JSON array
    created_at          INTEGER NOT NULL,
    updated_at          INTEGER NOT NULL,
    revoked_at          INTEGER
);
```

**Non-negotiables**

1. **Master key path:** `~/.config/tubekit/master.key` with mode `0600`. NEVER
   in `.env` of the repo, NEVER in systemd unit `Environment=` directives
   (process listing leaks). Loaded by the server at boot; failure to load is
   a hard startup error with a remediation hint:
   ```
   error: master key not found at ~/.config/tubekit/master.key
   run: tubekit auth init-master-key
   ```
2. **Key rotation:** CLI `tubekit auth rotate-master-key --new-key-file <path>`
   re-encrypts every row in a single transaction. Documented runbook
   (`docs/runbooks/master-key-rotation.md`).
3. **Backup/recovery:** runbook `docs/runbooks/state-db-backup.md` documents:
   `state.db` + `master.key` are the two artifacts that must be backed up
   together; losing either renders refresh tokens unusable; OAuth re-bootstrap
   is the only recovery (D12).
4. **Token refresh persistence:** when Google rotates a refresh token mid-flow,
   `tubekit` updates the stored cipher AND emits an
   `oauth.token_refreshed` audit event (D3) with old and new fingerprints
   (never plain).
5. **Schema migrations:** Alembic from day 1, even with one table. `state.db`
   carries the schema version; mismatched server↔DB versions refuse to start.

**Rejected**

- *Per-channel `.enc` files on disk* — state scattered, no transaction with
  audit log, race conditions under concurrent refresh.
- *OS keyring* — not reliably available on a headless cloud VM.
- *Vault as default* — couples local dev to network/cloud auth; slows the
  inner loop.

---

### D3 — Audit log: state-changing events + hash chain

**Problem.** The audit log is the project's most defensible feature.
It must be tamper-evident (not just append-only), narrowly scoped (read
operations are noise), and verifiable from the CLI.

**Decision.** SQLite table `audit_events` in `state.db`. Each row carries a
`prev_hash` and a `row_hash`, forming a Merkle-style chain. RAISE triggers
prevent UPDATE/DELETE. Reads do **not** generate audit rows (they live in
OpenTelemetry traces).

**Schema**

```sql
CREATE TABLE audit_events (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,  -- monotonic
    occurred_at     INTEGER NOT NULL,                   -- unix nanos
    event_type      TEXT NOT NULL,                       -- see catalog below
    channel_alias   TEXT,                                -- nullable for system events
    channel_id      TEXT,
    actor_type      TEXT NOT NULL,                       -- 'stdio' | 'http_token'
    actor_id        TEXT NOT NULL,                       -- token_id for HTTP, 'local' for stdio
    payload_json    TEXT NOT NULL,                       -- canonical JSON, no secrets
    prev_hash       TEXT NOT NULL,                       -- 64-char hex sha256
    row_hash        TEXT NOT NULL                        -- 64-char hex sha256
);

CREATE TRIGGER audit_events_no_update BEFORE UPDATE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER audit_events_no_delete BEFORE DELETE ON audit_events
  BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
```

**Hash chain construction**

```python
canonical    = json.dumps(payload, sort_keys=True, separators=(',', ':'))
# Attribution is folded INTO the hash (not merely persisted) so re-attribution of
# a recorded action is detectable by verify_chain (non-repudiation; audit #2,
# 2026-06-15). Serialized via canonical-JSON so None (null) is distinct from "null".
attribution  = json.dumps(
    {'actor_type': actor_type, 'actor_id': actor_id,
     'channel_alias': channel_alias, 'channel_id': channel_id},
    sort_keys=True, separators=(',', ':'),
)
row_hash     = sha256(
    f"{prev_hash}|{seq}|{occurred_at}|{event_type}|{attribution}|{canonical}"
).hexdigest()
```

> **Chain-format change (audit #2):** the `attribution` segment was added to the
> hashed material after the initial design; a chain written before that change
> must be re-genesised. The canonical implementation is `compute_row_hash` in
> `src/tubekit/audit/log.py`.

- **Canonical JSON** is mandatory (`sort_keys=True`, `separators=(',', ':')`).
  Verify must be deterministic.
- **Genesis row** uses `prev_hash = "0" * 64`. Documented in code constant
  `GENESIS_PREV_HASH` and in this ADR.
- **Defense in depth:** hash chain *detects* tampering, triggers *prevent* it.
  Both layers ship.

**Event catalog (MVP)**

| event_type | payload fields (after `channel_alias`, `channel_id`) |
|---|---|
| `video.uploaded` | `video_id`, `idempotency_key`, `ai_disclosure`, `video_sha256` |
| `video.thumbnail_set` | `video_id`, `thumbnail_sha256` |
| `video.metadata_updated` | `video_id`, `fields_changed: {field: {before, after}}` |
| `oauth.token_granted` | `scopes`, `token_fp` |
| `oauth.token_refreshed` | `old_token_fp`, `new_token_fp` |
| `oauth.token_revoked` | `reason` |
| `oauth.master_key_rotated` | `token_fp`, `rows_rotated` — one row per credential re-encrypted under a new master key. Not an `old_fp -> new_fp` transition: the fingerprint is over the plaintext refresh token, which the rotation does not touch. |
| `compliance.validation_run` | `input_sha256`, `passed`, `violations: [{rule_id, severity}]` |
| `rate_limit.quota_exceeded` | `bucket_key`, `tool`, `units_required`, `units_remaining`, `quota_per_day` |
| `oauth.token_expired_detected` | `token_fp`, `last_refresh_attempt_at`, `upstream_error_message` |
| `idempotency.conflict_detected` | `idempotency_key`, `stored_video_sha256`, `submitted_video_sha256` |
| `auth.token_used` (HTTP only) | `tool`, `client_ip_prefix` (/24), `outcome` (`ok` \| `revoked` \| `expired` \| `scope_denied`) |

**Non-negotiables**

1. **No secrets in payload, ever.** Refresh tokens, Bearer tokens, master
   keys, OAuth authorization codes never appear in plain. Only **fingerprints**
   (`sha256(secret)[:8]`).
2. **Retention:** default TTL 365 days. Configurable via
   `TUBEKIT_AUDIT_RETENTION_DAYS`. Beyond TTL, rows are **sealed**, not
   deleted (see point 4).
3. **Export:** `tubekit audit export --from <date> --to <date> --format jsonl|csv`.
4. **Sealing (anti-bloat):** every 50,000 rows OR every calendar month
   (whichever first), a `seal` event is appended carrying the
   `segment_master_hash` of the segment. Sealing **does not delete** in-table
   rows (the RAISE triggers prevent it by design); instead it exports the
   segment to `audit_seg_<n>.jsonl.zst` with a sidecar `.sha256` file, for
   off-database verifiability and external archival. Subsequent verify
   operations can short-circuit older segments via the seal event's
   `segment_master_hash` and only re-verify the live tail. Rotation of the
   SQLite file itself (if it grows beyond operational limits) is a v1.1
   concern tracked in §6 Open Questions.
5. **Performance targets** (documented in runbook):
   - Append: O(1), p95 < 5 ms.
   - Verify: O(N) within a segment; ~100 ms for 10 k rows, ~1–2 s for 1 M
     rows. Above this, sealing is mandatory.

**CLI**

- `tubekit audit append-test` — internal-only diagnostic.
- `tubekit audit verify [--from-seq N] [--to-seq M]` — recomputes chain, exits
  non-zero on mismatch, prints first divergent `seq`.
- `tubekit audit export ...` — see above.
- `tubekit audit seal` — manual sealing (auto-sealing also configurable).

**Rejected**

- *Log everything, including reads* — volume balloons, queries slow, the
  signal-to-noise drops. Reads belong in OpenTelemetry traces.
- *Append-only triggers without hash chain* — prevents DB-level tampering but
  not file-level tampering of `state.db` itself. Hash chain detects both.
- *Minimal log (just uploads)* — discards the audit trail's evidentiary value.

---

### D4 — Compliance rules: `@rule` decorator (rules-as-code)

**Problem.** `validate_compliance` must return a `ComplianceReport` that an
LLM can read and act on. The rule corpus has to be extensible without
losing type safety.

**Decision.** Rules are Python functions registered at import time via an
`@rule` decorator. Each rule is pure (`VideoMetadata → Violation | None`).
A CLI command exports the catalog as YAML/JSON for external auditors and
documentation. v1.1 will add a plug-in directory.

**Decorator**

```python
@rule(
    id="AI_DISCLOSURE_MISSING",
    severity=Severity.ERROR,
    field="metadata.ai_disclosure",
)
def check_ai_disclosure(meta: VideoMetadata) -> Violation | None: ...
```

**Pydantic / dataclass models** (`tubekit.models.compliance`):

```python
class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"

class Action(StrEnum):
    SET = "set"
    REMOVE = "remove"
    TRUNCATE = "truncate"
    REPLACE_REGEX = "replace_regex"

@dataclass(frozen=True)
class Suggestion:
    action: Action
    field: str
    value: Any | None = None        # for SET / TRUNCATE (max length)
    pattern: str | None = None      # for REPLACE_REGEX
    replacement: str | None = None  # for REPLACE_REGEX

@dataclass(frozen=True)
class Violation:
    rule_id: str
    severity: Severity
    field_path: str
    human_message: str
    suggestion: Suggestion | None = None

@dataclass(frozen=True)
class ComplianceReport:
    passed: bool                    # not any(v.severity == ERROR for v in violations)
    violations: list[Violation]
    rule_count: int                 # rules evaluated
    metadata_sha256: str            # for audit correlation
```

**MVP rules** (7 fixed + 1 optional)

| rule_id | severity | field | description |
|---|---|---|---|
| `AI_DISCLOSURE_MISSING` | ERROR | `metadata.ai_disclosure` | bool flag must be present and true when content is AI-generated |
| `TITLE_EMPTY` | ERROR | `metadata.title` | empty / whitespace-only |
| `TITLE_TOO_LONG` | ERROR | `metadata.title` | `len(title) > 100` |
| `DESCRIPTION_TOO_LONG` | ERROR | `metadata.description` | `len(description) > 5000` |
| `TAGS_TOO_MANY_CHARS` | ERROR | `metadata.tags` | `sum(len(t) for t in tags) > 500` |
| `KIDS_FLAG_NOT_SET` | WARNING | `metadata.made_for_kids` | field unset (forces explicit decision; **does not** classify by content patterns) |
| `CLICKBAIT_PATTERN` | WARNING | `metadata.title` | matches one of 5 regexes documented in code: `YOU WON'T BELIEVE`, `GONE WRONG`, `DOCTORS HATE`, `SHOCKED`, `FINALLY THE TRUTH` |
| `THUMBNAIL_MISSING` | WARNING | `thumbnail` | optional MVP; warns if no thumbnail accompanies upload |

**Explicitly out of MVP**

- `MISLEADING_THUMBNAIL_HINT` — requires real visual analysis. Not
  automatable now.
- `KIDS_CONTENT_UNDECLARED` via title/description patterns — legally sensitive,
  false-positives are dangerous. Replaced by `KIDS_FLAG_NOT_SET` which simply
  forces an explicit decision.

**CLI**

- `tubekit compliance list` — id, severity, field, description.
- `tubekit compliance manifest [--format yaml|json]` — exports the catalog
  for external auditors (this is the "rules-as-data" affordance without
  needing a runtime predicate engine).
- `tubekit compliance test <fixture.json>` — runs the report against a
  saved fixture and pretty-prints violations + suggestions.

**v1.1 plug-in point**

`~/.config/tubekit/rules/*.py` files are imported at startup (with `@rule`
registrations). Plug-ins inherit the same type safety; the registry is
read-only after boot.

**Rejected**

- *YAML rules with a predicate engine* — needs a predicate DSL, security
  surface (eval), loses static typing.
- *Hardcoded rules without the decorator* — no catalog introspection, no
  manifest export.

---

### D5 — Rate limiting: logical per-channel buckets, physical per-GCP-project

**Problem.** YouTube Data API v3 quota is enforced **per Google Cloud project**,
not per channel. Multiple channels can share a project (and a quota). We want
the conceptual cleanliness of per-channel accounting AND the physical accuracy
of project-level enforcement.

**Decision.** Each `ChannelConfig` declares `gcp_project_id` and
`quota_per_day`. The runtime maintains a **physical bucket per
`gcp_project_id`** (the unit of real enforcement) and a **logical
attribution per channel** (for telemetry and "who used what"). Channels
sharing a project share a bucket. Hard fail on exhaustion with a structured
error.

**Quota ledger schema**

```sql
CREATE TABLE quota_ledger (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at     INTEGER NOT NULL,
    bucket_key      TEXT NOT NULL,      -- e.g. "gcp-consumer-prod#data"
    channel_alias   TEXT NOT NULL,      -- attribution
    tool            TEXT NOT NULL,
    units           INTEGER NOT NULL,   -- positive = used; negative = reset
    units_remaining INTEGER NOT NULL    -- post-decrement snapshot
);

CREATE TABLE quota_buckets (
    bucket_key      TEXT PRIMARY KEY,
    quota_per_day   INTEGER NOT NULL,
    units_used      INTEGER NOT NULL,
    last_reset_at_la_date TEXT NOT NULL  -- YYYY-MM-DD in America/Los_Angeles
);
```

**Tool quota cost table** (hard-coded constant `TOOL_QUOTA_COST`):

| tool | units | API |
|---|---:|---|
| `upload_video` | 1600 | Data v3 |
| `set_thumbnail` | 50 | Data v3 |
| `update_metadata` | 50 | Data v3 |
| `get_video_status` | 1 | Data v3 |
| `list_my_videos` | 1 | Data v3 |
| `validate_compliance` | 0 | (local only) |
| `get_analytics` | 1 | **Analytics** (separate bucket) |
| `get_channel_report` | 7 | **Analytics** |
| `get_video_report` | 5 | **Analytics** |
| `get_portfolio_report` | 3 | **Analytics** (per channel iterated) |
| `check_oauth` | 0 | (OAuth liveness only; not in `TOOL_QUOTA_COST`) |
| `request_ingest_upload` | 0 | (HTTP-only broker; not in `TOOL_QUOTA_COST`) |

Report tools charge a fixed nominal query count against the `#analytics`
bucket — a conscious approximation of the variable ~3–8 real upstream queries
(§3.10). `check_oauth` and `request_ingest_upload` make no metered YouTube call,
so they are absent from `TOOL_QUOTA_COST` and cost 0 (§3.8, §3.9).

**Non-negotiables**

1. **Atomic decrement:** the read-check-write happens inside
   `BEGIN IMMEDIATE` SQLite transaction. Two concurrent uploads cannot both
   pass the check when only one fits in the remaining budget.
2. **Reset boundary:** logical day boundary is **midnight `America/Los_Angeles`**
   (Google's published reset time), not UTC. **Lazy reset**: on first
   request of the new local day, `quota_buckets.units_used` is zeroed and a
   `quota.reset` ledger row is appended. No cron, no scheduler.
3. **Soft warning < 2000 units remaining:** every successful tool result for
   that bucket includes an optional `quota_warning: { remaining: int,
   reset_at_unix: int }` field. Allows proactive agents to throttle
   themselves.
4. **Hard fail on exhaustion:** `ToolError` with `code="quota_exceeded"`
   (D8), payload:
   ```json
   {
     "bucket_key": "gcp-consumer-prod#data",
     "channels_sharing_bucket": ["alpha", "beta"],
     "units_required": 1600,
     "units_remaining": 320,
     "quota_per_day": 10000,
     "reset_at_unix": 1748505600,
     "retry_after_seconds": 18420,
     "suggestion": "Try channel='beta' (different gcp_project, 8400 units remaining) or wait 5h7m."
   }
   ```
   A `rate_limit.quota_exceeded` event is also appended to the audit log (D3)
   with `bucket_key`, `tool`, `units_required`, `units_remaining`,
   `quota_per_day`. Traceability of "who exhausted the quota" does not depend
   solely on telemetry.
5. **Analytics API has its own bucket:** `bucket_key` suffix `#analytics`,
   `quota_per_day` defaulting to 50,000. Tracked independently from
   `#data`.
6. **OpenTelemetry signals** (mandatory):
   - Gauge `tubekit.quota.units_remaining{bucket_key}`
   - Counter `tubekit.quota.exceeded_total{bucket_key, tool}`
   - Span attribute `tubekit.quota.units_required`, `tubekit.quota.bucket_key`
7. **CLI demo:** `tubekit quota status` — colored progress bars per physical
   bucket with per-channel attribution beneath. Pure polish.

**Rejected**

- *Cooperative queue with internal backoff* — blocks MCP connection, violates
  "errors as data", doesn't scale on HTTP/SSE, harder to debug.
- *One global bucket* — breaks the multi-tenant story; doesn't reflect
  Google's reality.

---

### D6 — Idempotency: hybrid client key + video-hash guard

**Problem.** Uploads are the most expensive, least-reversible operation. A
retry must not duplicate the video; a typoed reuse of the same key with a
different file must not silently return the previous result.

**Decision.** The `upload_video` tool **requires** `idempotency_key: str`
from the client. The server stores `(channel_alias, idempotency_key) →
result` for 24 hours, **plus** the `video_sha256` of the upload. On replay:
hash matches → return cached result; hash differs → return
`idempotency_conflict`.

**Ledger schema**

```sql
CREATE TABLE idempotency_ledger (
    channel_alias       TEXT NOT NULL,
    idempotency_key     TEXT NOT NULL,
    video_sha256        TEXT NOT NULL,
    tool                TEXT NOT NULL,        -- 'upload_video' for MVP
    result_json         TEXT NOT NULL,        -- successful tool result envelope
    created_at          INTEGER NOT NULL,
    expires_at          INTEGER NOT NULL,
    PRIMARY KEY (channel_alias, idempotency_key)
);

CREATE INDEX idx_idempotency_expires ON idempotency_ledger(expires_at);
```

**Non-negotiables**

1. **Key format:** opaque string, length 8..128, charset `[A-Za-z0-9_-]`.
   The server does not parse it; it is the client's promise of uniqueness
   within `(channel, 24h)`.
2. **TTL:** 24h sliding from `created_at`. A `tubekit_idempotency_gc`
   background task (cron in systemd timer) deletes expired rows. NOT
   inline-on-read to avoid lock contention.
3. **`IdempotencyConflictError`** (returned as `ToolError`,
   `code="idempotency_conflict"`):
   ```json
   {
     "channel_alias": "alpha",
     "idempotency_key": "upload-batch-2026-05-28-track-04",
     "stored_video_sha256": "ab12...",
     "submitted_video_sha256": "cd34...",
     "stored_created_at_unix": 1748460000,
     "message": "idempotency_key reused with a different video. If this is intentional, use a new key."
   }
   ```
4. **Replay semantics:** when `video_sha256` matches, the server **does not**
   re-call YouTube. It returns the stored `result_json` and emits a
   `replay=true` OpenTelemetry attribute. The replay also re-emits no audit
   event (the original `video.uploaded` row is authoritative).
5. **Eligibility for MVP:** only `upload_video`. Other state-changers
   (`set_thumbnail`, `update_metadata`) are inherently idempotent at the
   YouTube level (PUT-like semantics) and do not need a ledger row. This is
   documented per-tool in §3.

**Rejected**

- *Server-derived from payload hash only* — two intentional uploads of the
  same content (re-upload of the same video) would be misinterpreted as retries.
- *Client key only, no hash check* — a typoed reuse silently returns the
  previous result. Dangerous.

---

### D7 — HTTP/SSE auth: per-caller API tokens with channel/tool scopes

**Problem.** stdio inherits OS trust. HTTP/SSE is exposed publicly behind
Traefik (demo + a remote private consumer). The auth model must
support:

- A throttled demo token reviewers can poke with.
- A scoped, revocable token for the remote consumer's prod use.
- Audit attribution per caller.

**Decision.** Native API tokens stored hashed in `state.db`, scoped per
channel and per tool. CLI manages issuance and revocation. Header is
`Authorization: Bearer tk_<random>`.

**Schema**

```sql
CREATE TABLE api_tokens (
    token_id            TEXT PRIMARY KEY,           -- short ULID, used in audit
    name                TEXT NOT NULL,
    description         TEXT,
    sha256_token        TEXT NOT NULL UNIQUE,       -- sha256(plain)
    allowed_channels    TEXT NOT NULL,              -- JSON array, ["*"] = wildcard
    allowed_tools       TEXT NOT NULL,              -- JSON array
    rate_limit_per_min  INTEGER,                    -- nullable
    rate_limit_per_day  INTEGER,                    -- nullable
    created_at          INTEGER NOT NULL,
    expires_at          INTEGER,                    -- nullable
    last_used_at        INTEGER,
    revoked_at          INTEGER,
    revoked_reason      TEXT
);
```

**Token format**

```
tk_<base64url(32 random bytes)>
```

The `tk_` prefix is a leak canary — secret scanners (Gitleaks, TruffleHog)
can pattern-match it.

**Non-negotiables**

1. **Hashed storage:** only `sha256(plain)` lives in DB. Comparison hashes
   the incoming token and queries by hash. Constant-time compare via
   `secrets.compare_digest` after lookup.
2. **Shown-once:** `tubekit auth issue` prints the plain token to stdout
   exactly once with a clear warning:
   ```
   This token will NOT be shown again. Copy it now.
   tk_abc123...
   ```
3. **Scopes:** `TokenScope { allowed_channels, allowed_tools, rate_limit_per_min,
   rate_limit_per_day, expires_at }`. AND semantics: every call checks both
   channel and tool are in the allow-list. `["*"]` is the wildcard for both.
4. **Standard header:** `Authorization: Bearer tk_xxx`. Integrates natively
   with Traefik forward-auth middlewares if needed later.
5. **Error envelope** (returned as JSON-RPC error, see D8):
   - `auth_required` (-32001), `auth_invalid` (-32002),
     `auth_revoked` (-32003), `auth_expired` (-32004),
     `auth_insufficient_scope` (-32005), `rate_limit_per_token` (-32006).
   - For `auth_insufficient_scope`, `data.required_scope` lists the missing
     items so the client knows what to ask for.
6. **Audit:** every HTTP call carrying an IDENTIFIED token appends one
   `auth.token_used` event (D3) with `token_id`, `tool`, `channel`, and
   `client_ip` truncated to /24 (PII minimization for the public demo).
   `outcome` is part of the audit contract and takes one of:
   `ok`, `revoked`, `expired`, `scope_denied`.
   Two rejections are deliberately NOT audited. `auth_required` and
   `auth_invalid` have no identified token to attribute a row to. And the
   per-token rate limit (point 7) is left out on purpose: a row per rejected
   request would let a throttled token write to the sealed, append-only chain
   without bound — precisely what the limiter exists to prevent. A token being
   throttled is still visible: its last successful call is the `ok` row right
   before the silence.
7. **Per-token rate limiting** (anti-abuse, **distinct** from YouTube quota
   in D5). A token bucket per `token_id` enforces `rate_limit_per_min` and
   `rate_limit_per_day`. Exceeding either returns
   `rate_limit_per_token` JSON-RPC error with `retry_after_seconds`.
   **MVP implementation note:** the window is an **in-process** `_SlidingWindow`
   (`transport/auth_middleware.py`), not a DB/shared store. Consequences,
   accepted for the single-worker MVP (D11, §8): the counter **resets on
   process restart**, and a multi-worker deployment would multiply the effective
   limit by worker count. Persisting it to a shared ledger keyed by
   `(token_id, window)` is the v1.1 path (audit #15). Documented as accepted so
   it cannot be mistaken for a durable guarantee.
8. **Optional expiry:** `expires_at` is nullable; demo tokens default to
   30 days expiry, prod tokens to no expiry unless requested. Renewal is
   manual re-issue.
9. **`last_used_at`** is updated on every call. `tubekit auth list
   --inactive-since 30d` is the dormant-token report.
10. **stdio has no tokens** — by design, not omission. The stdio transport
    inherits the OS user's trust. This is documented in §3.7 (Transports).
11. **CLI**

| command | purpose |
|---|---|
| `tubekit auth issue --name <n> --channels <a,b> --tools <upload,validate> [--rate-limit 60/min,1000/day] [--expires-at <iso>] [--description <s>]` | issue a new token, print plain once |
| `tubekit auth list [--active | --revoked | --inactive-since <duration>]` | report |
| `tubekit auth show <token_id>` | metadata only, never the plain |
| `tubekit auth revoke <token_id> --reason <s>` | sets `revoked_at` and `revoked_reason` |
| `tubekit auth rotate <token_id>` | revokes and re-issues with the same scopes |

**Rejected**

- *Single shared Bearer in env var* — no caller differentiation, rotate =
  restart server.
- *OAuth2 client-credentials with JWT* — overkill for MVP, adds jwks
  rotation surface.

---

### D8 — Error envelope: middleware vs in-tool errors

**Problem.** MCP runs on JSON-RPC, which has a native error channel
(`{ error: { code, message, data } }`). But LLM clients reason best about
**parseable structured payloads** in a successful response. Where do we
draw the line?

**Decision.** The dividing line is **WHEN** the error happens.

- **Before the tool body executes** (middleware: auth, transport, protocol,
  per-token rate limit, schema decode failure of the JSON-RPC envelope) →
  JSON-RPC error.
- **Inside the tool body** (validation of tool-specific input, business
  rules, upstream YouTube, idempotency conflict, channel-level OAuth
  expiry) → MCP `tool result` with `ok=false` and a structured `error`.

**Pydantic envelope** (`tubekit.models.envelope`):

```python
class ErrorCode(StrEnum):
    VALIDATION_ERROR        = "validation_error"
    COMPLIANCE_VIOLATION    = "compliance_violation"
    QUOTA_EXCEEDED          = "quota_exceeded"
    OAUTH_CHANNEL_EXPIRED   = "oauth_channel_expired"
    IDEMPOTENCY_CONFLICT    = "idempotency_conflict"
    UPSTREAM_ERROR          = "upstream_error"
    NOT_FOUND               = "not_found"
    PRECONDITION_FAILED     = "precondition_failed"
    API_NOT_ENABLED         = "api_not_enabled"   # 403 accessNotConfigured/SERVICE_DISABLED

class ToolError(BaseModel):
    code: ErrorCode
    message: str
    details: dict[str, Any]    # schema is per-code, documented per-tool

class ToolResultSuccess(BaseModel):
    ok: Literal[True] = True
    data: dict[str, Any]
    quota_warning: dict | None = None   # optional, see D5

class ToolResultFailure(BaseModel):
    ok: Literal[False] = False
    error: ToolError

ToolResult = ToolResultSuccess | ToolResultFailure   # discriminated on `ok`
```

**JSON-RPC error code mapping**

| code (int) | slug | when |
|---:|---|---|
| -32600 | `invalid_request` | malformed JSON-RPC envelope |
| -32601 | `tool_not_found` | unknown tool name |
| -32603 | `internal_server_error` | unhandled exception (with `data.trace_id`) |
| -32001 | `auth_required` | HTTP, no `Authorization` header |
| -32002 | `auth_invalid` | unknown / malformed token |
| -32003 | `auth_revoked` | token has `revoked_at` |
| -32004 | `auth_expired` | token past `expires_at` |
| -32005 | `auth_insufficient_scope` | channel or tool not in allow-list |
| -32006 | `rate_limit_per_token` | per-D7 token bucket exhausted |

**Per-tool error-code documentation**

Every tool's docstring AND its FastMCP schema declares the set of
`ErrorCode` values it can return. The LLM (and code-readers) can know the
failure surface without invoking. Example (in `tools/upload_video.py`):

```python
"""
Possible error codes:
  validation_error, compliance_violation, quota_exceeded,
  oauth_channel_expired, idempotency_conflict, upstream_error
"""
```

**Telemetry**

- OpenTelemetry span `status=ERROR` for **any** failure (JSON-RPC or
  in-tool).
- Span attributes: `tubekit.error.code` (slug or JSON-RPC code),
  `tubekit.error.layer` ∈ `{middleware, tool}`.
- Audit log persists these in-tool failures: `compliance_violation`,
  `oauth_channel_expired`, `idempotency_conflict`,
  `quota_exceeded`. The others (`validation_error`, `not_found`,
  `precondition_failed`, `api_not_enabled`, transient `upstream_error`) live in
  traces only.

**`api_not_enabled` (added post-MVP, tubekit #31).** A Google API 403 is
ambiguous: an insufficient/dead OAuth grant (`insufficientPermissions`, refresh
failure) versus the GCP *project* having the API disabled (`accessNotConfigured`
on the Data API, `SERVICE_DISABLED` in a google.rpc.ErrorInfo). Only the first
is fixed by re-consenting. The upstream layer reads the `reason` from the
`HttpError` body and raises `ApiNotEnabled` (a sibling of `OAuthExpiredError`)
for the second, mapping to `api_not_enabled` with a `suggestion` + `help_url`
console deep-link — so the agent is told to enable the API, not to re-auth a
grant that is already valid. It can surface on any Google-API-backed tool, most
commonly the Analytics reports (the Analytics API is enabled separately from
Data v3).

**Demo:** README shows a "self-correction loop" — LLM submits
an upload missing AI disclosure, receives `compliance_violation` with
`Suggestion(action=SET, field="metadata.ai_disclosure", value=true)`,
applies it, re-calls successfully. Single image, whole philosophy.

**Rejected**

- *Everything as JSON-RPC error* — most MCP clients do not surface `data`
  well, structured retry semantics are lost.
- *Everything as tool result* — breaks protocol semantics; auth failure
  should not be reported as "tool ran fine, here's the auth error".

---

### D9 — Telemetry: traces + metrics + correlated logs, OTLP optional

**Problem.** OpenTelemetry is one of the listed differentiators. It must
provide three signals (traces, metrics, structured logs), correlate them,
and degrade gracefully when no collector is present (local dev, demo
review).

**Decision.** All three signals. OTLP gRPC exporter when
`TUBEKIT_OTLP_ENDPOINT` is set; otherwise a no-op exporter (or console in
`DEBUG`). A `docker-compose.demo.yml` ships Jaeger + Prometheus + Grafana
with pre-built dashboards for the demo stack.

**Signals — concrete content**

*Traces* — root span per tool call, with explicitly named sub-spans:

```
tool.<name>
├── auth.token_check         (HTTP transport only)
├── quota.check_and_decrement
├── compliance.evaluate      (upload_video, validate_compliance)
├── oauth.refresh_token      (when refresh is needed)
├── youtube.<operation>      (manually instrumented, see point 7)
├── audit.append_event
└── sqlite.transaction       (when present)
```

*Metrics* (catalog):

| name | type | labels |
|---|---|---|
| `tubekit.tool_calls_total` | counter | `tool`, `channel`, `outcome` (`ok` / error_code) |
| `tubekit.compliance_violations_total` | counter | `rule_id`, `severity` |
| `tubekit.oauth_refresh_total` | counter | `channel`, `outcome` |
| `tubekit.upstream_errors_total` | counter | `tool`, `http_status` |
| `tubekit.quota.units_remaining` | gauge | `bucket_key` |
| `tubekit.tool_duration_seconds` | histogram | `tool` |
| `tubekit.upload_duration_seconds` | histogram | `channel` |

*Logs* (structlog, JSON line-per-event):
- Every log record carries `trace_id`, `span_id` injected from the active
  OTel span context. `grep trace_id=… jaeger | logs` is one trivial step.
- Log level configurable via `TUBEKIT_LOG_LEVEL`, format via
  `TUBEKIT_LOG_FORMAT` (`json` default; `console` for local).

**Config env vars** (zero-crash defaults)

| var | default | meaning |
|---|---|---|
| `TUBEKIT_OTLP_ENDPOINT` | unset → NoOp/Console | OTLP gRPC endpoint |
| `TUBEKIT_OTEL_SERVICE_NAME` | `tubekit-mcp` | resource attribute |
| `TUBEKIT_OTEL_SAMPLING_RATIO` | `1.0` | parent-based / trace-id ratio; **errors are always upsampled to 1.0** |
| `TUBEKIT_LOG_LEVEL` | `INFO` | log level |
| `TUBEKIT_LOG_FORMAT` | `json` | `json` or `console` |
| `TUBEKIT_ENV` | `dev` | `deployment.environment` resource attribute |

**Resource attributes**: `service.name`, `service.version` (read from
`pyproject.toml`), `service.instance.id` (random ULID per process),
`deployment.environment`.

**Span attribute conventions** (consistent across spans):

| attribute | example |
|---|---|
| `tubekit.tool` | `"upload_video"` |
| `tubekit.channel.alias` | `"alpha"` |
| `tubekit.channel.id` | `"UCabc..."` |
| `tubekit.token.id` | short ULID, **never plain token** |
| `tubekit.bucket.key` | `"gcp-consumer-prod#data"` |
| `tubekit.idempotency_key` | client's key |
| `tubekit.upstream` | `"youtube.videos.insert"` |
| `tubekit.error.code` | slug or JSON-RPC code |
| `tubekit.error.layer` | `"middleware"` / `"tool"` |

**Privacy (must-not-export blacklist)**

A central `SafeAttributes` helper filters attribute keys before export:

- NEVER export: refresh tokens, master keys, plain API tokens, OAuth
  authorization codes (in any form, even truncated).
- NEVER export: full client IP — only `/24` prefix on the public demo.
- DO export: fingerprints (`sha256(secret)[:8]`), aliases, IDs, token_id.
- Keys matched by the regex `(?i)(token|secret|key|password|authorization)`
  trigger an automatic redaction at the exporter boundary, with a
  test-level assertion that no row of the audit log or telemetry attr ever
  leaks plain values.

**No auto-instrumentation noise**

The `google-api-python-client` and `httpx` auto-instrumentations are
**explicitly disabled**. Upstream calls are wrapped in a single manual
span `youtube.<operation>` with shape attributes only. Volume in / signal
out.

**Demo stack** (`docker-compose.demo.yml` at repo root):

```yaml
services:
  jaeger:    # OTLP receiver, UI on :16686
  otelcol:   # OTel Collector, routes traces→Jaeger, metrics→Prometheus
  prometheus:
  grafana:   # provisioned dashboards from docs/grafana/*.json
```

Dashboards committed to `docs/grafana/`:

- *Uploads per channel* (counter rate by channel)
- *Quota remaining per bucket* (gauge, alerted < 10%)
- *Error rate by code* (counter rate by `outcome`)
- *Tool duration p50/p95* (histogram quantile)
- *OAuth refresh rate per channel*

Command: `make demo-stack-up`. Screenshots in README.

**Health endpoint**

- HTTP: `GET /healthz` → JSON. The response is **credential-dependent**, because
  the per-channel detail is not liveness information — it names every project
  hosted on the server and the window in which each OAuth grant is re-consented.
  - No/invalid Bearer: `{version, uptime_seconds, db_status, otlp_reachable,
    channels_configured}`. Never a 401 — container health checks read the status
    code only, so refusing would mark a healthy server unhealthy.
  - Valid Bearer: adds `channels: [{alias, oauth_grant_stored,
    quota_bucket}]`, narrowed to the token's `allowed_channels`. Scope is checked
    against the `tubekit.health` tool, the MCP mirror of this route.
  - `oauth_grant_stored` is a boolean — a credential row exists — and replaced
    `oauth_valid_until_unix`, which the persisted store returned as `None`
    unconditionally because refresh grants carry no expiry it tracks. A field
    that is constant across every state is not health information: it was read
    as "never bootstrapped" and produced a false operational finding. Liveness
    belongs to `check_oauth`, which refreshes for real at zero quota.
- stdio: tool `tubekit.health()` returns the same information; over HTTP its
  channel listing is likewise narrowed to the caller's scope, since the tool is
  channel-less and therefore exempt from the gate's channel check.

**Separation: audit log ≠ telemetry** (explicit)

- **Audit log** → SQLite, hash-chained, **durable**, used for compliance
  attestation, queried by humans/CLI.
- **OTel traces** → ephemeral collector, used for debugging.
- Critical events (uploads, OAuth events, compliance violations, quota
  exhaust) are emitted to **both**.

**Rejected**

- *OTLP mandatory* — breaks local dev.
- *Only structured logs* — loses the differentiator.

---

### D10 — Framework: FastMCP `~=3.3` over the official SDK's low-level API

**Problem.** FastMCP is now part of the official MCP Python SDK (since
2024), but the standalone `fastmcp` package (`jlowin/fastmcp`) has
evolved through a 3.x rewrite with Providers and Transforms. We need to
pin the right path.

**Decision.** Depend on the standalone `fastmcp` package, pinned `~=3.3`.

**FastMCP ecosystem status (verified 2026-05-28)**

- The `mcp` package (official Anthropic SDK) embeds FastMCP 1.x as
  `mcp.server.fastmcp`. That API is stable but feature-frozen at the 1.x
  surface.
- The standalone `fastmcp` package (jlowin/fastmcp) is at v3.3.1
  (2026-05-15) with v3.4.0b1 in pre-release; it powers an estimated ~70%
  of public MCP servers and ships features (transports, transforms,
  middleware) that the embedded 1.x lacks.
- A systemic vulnerability in the SDK family was disclosed by OX Security
  on 2026-04-15. We pin to a patched line: **`fastmcp~=3.3` AND
  `mcp>=1.27`** (declared in `pyproject.toml`), with Dependabot watching
  CVE alerts.

**Comparison**

| Concern | FastMCP 3.x (chosen) | MCP SDK low-level handlers |
|---|---|---|
| Tool definition | `@mcp.tool` decorator, Pydantic-derived schema | Manual `list_tools` / `call_tool` handlers, schema by hand |
| Transports | stdio + SSE + streamable-http built-in, swappable | Build per transport |
| Middleware | Native middleware chain (auth, rate-limit, audit, retries) | Roll your own |
| Schema generation | Automatic from Pydantic v2 + docstring | Manual JSON Schema |
| Providers / Transforms | Composition primitives (3.x) | None |
| Boilerplate | Low | High |
| Lock-in | Moderate (decorator + middleware shape) | Lower |

**Lock-in mitigation**

The `tubekit.tools/` package contains only thin `@mcp.tool` wrappers that
delegate to `tubekit.services/` (pure Python, no FastMCP imports).
Services own the business logic; tools own the protocol shape. If a
migration to low-level handlers were ever required, the rewrite would be
mechanical and confined to `tools/` and `transport/`.

**Rejected**

- *MCP SDK low-level handlers* — pre-MVP velocity cost outweighs the
  lock-in benefit; the hexagonal split above already neutralizes most of
  the lock-in.
- *FastMCP 1.x embedded in `mcp` SDK* — feature-frozen, missing the
  transport and middleware abstractions we rely on.

---

### D11 — Transport deployment topology: two entry points, no dual-stack runtime

**Problem.** A single process serving both stdio and HTTP/SSE would
multiplex two distinct concurrency / lifecycle / failure models in one
event loop. Either transport crashing would take down the other.

**Decision.** Two **entry points** in the same Python package, each with
its own console script:

| script | transport | use |
|---|---|---|
| `tubekit-mcp-stdio` | stdio | local consumers (dev) |
| `tubekit-mcp-http` | HTTP/SSE + auth | Oracle prod behind Traefik |

Both share `tubekit.services/*`, `tubekit.audit/*`, `tubekit.compliance/*`,
etc. Only the `transport/` layer differs.

**Deployment**

- systemd unit `tubekit-http.service` runs `tubekit-mcp-http` on
  `127.0.0.1:8080`, behind Traefik with TLS + Bearer.
- `tubekit-mcp-stdio` is invoked on demand by local MCP clients (local MCP
  client configs, dev runs).
- No IPC between the two; both read/write the same `state.db` (SQLite WAL
  mode, concurrent reads safe; writes serialized).

**Non-negotiables**

1. SQLite **WAL mode** mandatory (`PRAGMA journal_mode=WAL`) so the two
   entry points can co-exist on the same `state.db`.
2. The HTTP entry point may run as multiple workers in v1.1; for MVP it
   is a single Python process. Documented.
3. Health probing: `tubekit-mcp-http` exposes `/healthz`; the stdio entry
   point's tool `tubekit.health()` returns the same payload.

**Rejected**

- *One process, both transports* — failure coupling, harder ops.

---

### D12 — OAuth interactive bootstrap

**Problem.** Onboarding a new channel needs a one-time interactive OAuth
grant. The same code path has to work on a desktop (browser available)
and on the headless cloud VM (no browser).

**Decision.** Three modes of the same CLI command. All end with a
refresh-token persisted via the configured `TokenStore` (D2) and a
`oauth.token_granted` audit event (D3).

**Local mode (browser):**

```
tubekit auth setup-channel <alias> \
    --gcp-project <project-id> \
    --client-secrets ./client_secret.json
```

Behaviour:

1. Loads Google's "installed app" client secrets.
2. Spins up a local HTTP listener on `http://127.0.0.1:8080` (port
   configurable).
3. Opens the user's browser to Google's consent screen.
4. On callback, exchanges code → refresh_token, stores via TokenStore,
   appends `oauth.token_granted`.

**Remote / headless mode (device code):**

```
tubekit auth setup-channel <alias> \
    --gcp-project <project-id> \
    --client-secrets ./client_secret.json \
    --device-code
```

Behaviour (Google's [Device Authorization Grant][device-grant]):

1. Server requests a device code from Google; prints:
   ```
   On any browser, visit https://www.google.com/device
   and enter the code:    AB-CD-EF
   ```
2. Polls Google until grant or timeout (15 min default).
3. On grant, exchanges → refresh_token, stores, audits.

**Remote / headless brand-channel mode (web, manual code paste):**

```
tubekit auth setup-channel <alias> \
    --gcp-project <project-id> \
    --client-secrets ./client_secret.json \
    --web
```

Behaviour (web authorization-code flow with a loopback redirect):

1. Prints Google's consent URL (`access_type=offline`, `prompt=consent`,
   `redirect_uri=http://localhost`); no local listener is started.
2. Operator authorizes, picking the **Brand Account**, then pastes back the
   bare `code` or the full `http://localhost/?code=…` redirect URL.
3. Exchanges code → refresh_token, stores, audits.

The device-code consent screen does **not** surface the Brand Account chooser,
so a device-code grant resolves to the signing-in Google account and
`channels.list?mine=true` returns 0 channels for a brand channel. The web flow
is the only headless mode that can bootstrap a brand channel; it is mutually
exclusive with `--device-code`. It uses the same Desktop/Web (loopback) client
as the local flow.

**Non-negotiables**

1. The CLI **never** prints the refresh_token. Only `token_fp[:8]` and the
   stored `channel_alias`.
2. `client_secret.json` is read once and **not** persisted by `tubekit`.
3. The chosen mode is recorded in the `oauth.token_granted` event's
   payload (`flow: "installed_app"`, `"device_code"` or `"web"`).
4. Scopes are passed via `--scopes` (comma-separated); defaults are the
   minimum scope set per tool (see §3, OAuth scope column).
5. Re-bootstrapping the same alias updates the row (with a new
   `oauth.token_granted` event) without losing audit history.

[device-grant]: https://developers.google.com/identity/protocols/oauth2/limited-input-device

**Rejected**

- *Single mode (browser only)* — does not work on a headless VM.
- *Service-account auth* — YouTube Data API does not support service
  accounts for the relevant scopes; user OAuth is the only option.

---

## 3. Tool Catalog

> Each entry is self-contained: input, output, error codes, OAuth scopes,
> quota cost, side effects, idempotency. §3.1–3.7 are the original MVP tools;
> §3.8 (`check_oauth`) and §3.9 (`request_ingest_upload`) were added post-MVP;
> §3.10 (`get_portfolio_report`/`get_channel_report`/`get_video_report`) added
> 2026-07-10. All are registered today (12 tools total). §3.11 lists v1.1
> tools not yet built.

### 3.1 `validate_compliance`

| | |
|---|---|
| Purpose | Run the rule registry against a `VideoMetadata` payload, return `ComplianceReport`. Pure-local; no YouTube call. |
| Input | `ValidateComplianceInput { channel: str, metadata: VideoMetadata, thumbnail_present: bool = false }` |
| Output (`data`) | `ComplianceReport` (see D4) |
| Possible error codes | `validation_error` (stdio + HTTP), `auth_insufficient_scope` (HTTP transport only) |
| OAuth scopes | none |
| Quota cost | 0 (no API call) |
| Side effects | audit `compliance.validation_run` event |
| Idempotent | yes (pure function) |

### 3.2 `upload_video`

| | |
|---|---|
| Purpose | Upload a video file with metadata, after compliance pass. |
| Input | `UploadVideoInput { channel: str, video_path: str, metadata: VideoMetadata, idempotency_key: str, privacy_status: Literal["private","unlisted","public"]="private", notify_subscribers: bool=false }` |
| Output (`data`) | `UploadVideoResult { video_id: str, status_url: str, replay: bool }` |
| Possible error codes | `validation_error`, `compliance_violation`, `quota_exceeded`, `oauth_channel_expired`, `idempotency_conflict`, `upstream_error` |
| OAuth scopes | `https://www.googleapis.com/auth/youtube.upload` |
| Quota cost | 1600 (Data v3) |
| Side effects | runs `validate_compliance` internally and aborts if `passed=false`; appends `video.uploaded` audit event with `video_sha256` |
| Idempotent | **yes** via `idempotency_key` (D6) |

### 3.3 `set_thumbnail`

| | |
|---|---|
| Purpose | Set a thumbnail on an existing video. |
| Input | `SetThumbnailInput { channel: str, video_id: str, thumbnail_path: str }` |
| Output (`data`) | `{ thumbnail_sha256: str, set_at_unix: int }` |
| Possible error codes | `validation_error`, `quota_exceeded`, `oauth_channel_expired`, `upstream_error`, `not_found` |
| OAuth scopes | `https://www.googleapis.com/auth/youtube` |
| Quota cost | 50 (Data v3) |
| Side effects | appends `video.thumbnail_set` audit event |
| Idempotent | inherently (YouTube treats it as PUT); no ledger row |

### 3.4 `update_metadata`

| | |
|---|---|
| Purpose | Partially update a video's title / description / tags / privacy_status / made_for_kids. |
| Input | `UpdateMetadataInput { channel: str, video_id: str, patch: VideoMetadataPatch }` |
| Output (`data`) | `{ fields_changed: { field: { before, after } } }` |
| Possible error codes | `validation_error`, `compliance_violation`, `quota_exceeded`, `oauth_channel_expired`, `upstream_error`, `not_found`, `precondition_failed` |
| OAuth scopes | `https://www.googleapis.com/auth/youtube` |
| Quota cost | 50 (Data v3) |
| Side effects | runs partial compliance against the **post-patch** metadata; appends `video.metadata_updated` with before/after diff |
| Idempotent | inherently (PUT-like); no ledger row |

### 3.5 `get_video_status`

| | |
|---|---|
| Purpose | Read upload processing status (uploaded / processing / processed / failed) and privacy status. |
| Input | `GetVideoStatusInput { channel: str, video_id: str }` |
| Output (`data`) | `{ upload_status: str, processing_status: str, privacy_status: str, license: str }` — plain strings straight off the API resource; a field YouTube omits is reported as `""`, never guessed. |
| Possible error codes | `validation_error`, `quota_exceeded`, `oauth_channel_expired`, `upstream_error`, `not_found` |
| OAuth scopes | `https://www.googleapis.com/auth/youtube.readonly` |
| Quota cost | 1 (Data v3) |
| Side effects | none (read); span only |
| Idempotent | yes |

### 3.6 `get_analytics`

| | |
|---|---|
| Purpose | Pull channel-level metrics (views, watch_time_minutes, subscribers gained/lost) over a window. |
| Input | `GetAnalyticsInput { channel: str, metrics: list[str], dimensions: list[str] = ["day"], start_date: date, end_date: date }` |
| Output (`data`) | `AnalyticsRows { columns: list[str], rows: list[list] }` |
| Possible error codes | `validation_error`, `quota_exceeded` (Analytics bucket), `oauth_channel_expired`, `api_not_enabled` (Analytics API disabled in the GCP project), `upstream_error` |
| OAuth scopes | `https://www.googleapis.com/auth/yt-analytics.readonly` |
| Quota cost | 1 (**Analytics** bucket, NOT Data v3) |
| Side effects | none |
| Idempotent | yes |

### 3.7 `list_my_videos`

| | |
|---|---|
| Purpose | Paginated list of channel uploads (id, title, published_at, privacy_status). |
| Input | `ListMyVideosInput { channel: str, page_size: int = 50, page_token: str | None = None }` |
| Output (`data`) | `{ items: [...], next_page_token: str | None }` |
| Possible error codes | `validation_error`, `quota_exceeded`, `oauth_channel_expired`, `upstream_error` |
| OAuth scopes | `https://www.googleapis.com/auth/youtube.readonly` |
| Quota cost | 1 (Data v3) |
| Side effects | none |
| Idempotent | yes |

### 3.8 `check_oauth`

| | |
|---|---|
| Purpose | Zero-quota OAuth liveness pre-flight: refresh a channel's stored grant against Google's OAuth token endpoint (no Data API call) and report whether it still works. Run before a quota-spending tool to avoid burning units on a revoked grant. |
| Input | `CheckOAuthInput { channel: str }` |
| Output (`data`) | `{ oauth_ok: bool, valid_until_unix: int \| None }` |
| Possible error codes | `validation_error` (unknown channel), `auth_insufficient_scope` (HTTP transport only) |
| OAuth scopes | none beyond the channel's stored grant (token-endpoint refresh only) |
| Quota cost | 0 (no Data v3 / Analytics call) |
| Side effects | may persist a rotated refresh token + emit `oauth.token_refreshed` (D3); no upload/metadata mutation |
| Idempotent | yes (read-only probe) |

> Like `tubekit.health`, this makes no upstream YouTube call and should sit in
> every API token's `allowed_tools`.

### 3.9 `request_ingest_upload`

| | |
|---|---|
| Purpose | Issue a one-time, channel-bound brokered upload URL so a remote client can PUT a multi-GB video the server then ingests — no ssh. The blob travels over the separate `PUT /ingest/{token}` HTTP endpoint, never over MCP/JSON-RPC. See **ADR 0002**. |
| Input | `RequestIngestUploadInput { channel: str, filename: str, size_bytes: int, sha256: str }` |
| Output (`data`) | `{ upload_url: str, curl: str, video_path: str, expires_at_unix: int }` |
| Possible error codes | `validation_error`, `precondition_failed` (ingest brokering not configured), `auth_insufficient_scope` (HTTP transport only) |
| OAuth scopes | none (issuance touches no YouTube API); the later `upload_video` carries `youtube.upload` |
| Quota cost | 0 (no YouTube quota; the endpoint is HTTP-only) |
| Side effects | persists a `pending` row in `ingest_uploads`; appends `ingest.upload.requested` audit event |
| Idempotent | no (each call mints a fresh single-use token) |

### 3.10 Reporting tools (2026-07-10)

`get_portfolio_report` → `get_channel_report` → `get_video_report` form a
read-only drill-down over the Analytics v2 targeted-query API. Decisions:

- **Monetization block always present** with `status ∈ {ok, no_monetary_scope,
  no_revenue_data}`; monetary sub-queries are gated on the stored token scope
  and a 403 there degrades to `no_revenue_data` (403 maps to OAuthExpiredError
  upstream — propagating it would misdiagnose a healthy non-YPP channel).
- **Fixed quota costs** (D5 note): report tools charge a fixed nominal
  query count (7/5/3 units) though real upstream query counts vary ~3–8
  (monetized channel report up to 8; portfolio ≤6 per channel) — a
  conscious approximation against the 50k/day analytics bucket; D5's "exact
  values" applies to the ledger entry, not the upstream call count.
- **Per-request principal passing** (2026-07-11):
  `AuthStampMiddleware` binds the resolved Principal (actor + `TokenScope`) to
  a request-scoped `ContextVar` (`transport/request_principal.py`), and
  `run_tool` reads it back — before the worker-thread offload — to hand each
  delegate a `dataclasses.replace` snapshot of `ServiceDeps` carrying that
  caller's `actor`/`token_scope`; the portfolio service filters channel
  enumeration by the snapshot's scope. The previous design stamped both onto
  the SHARED mutable deps, which raced between concurrently offloaded tool
  bodies: for `actor` that risked audit misattribution, but `token_scope`
  gates **authorization**, so a concurrent restamp could narrow or widen a
  caller's channel filter — a potential cross-channel read. A concurrency
  regression test (`tests/unit/transport/test_request_principal.py`) proves
  two overlapping calls with different token scopes each observe their own.
- Read tools append no audit events (consistent with get_analytics).

### 3.11 v1.1 — listed for visibility, out of MVP scope

- `schedule_publish` — `publishAt` scheduling, requires distinct compliance pass.
- `get_channel_stats` — channel-level totals.
- `read_comments` — paginated comment read.

---

## 4. Project Structure

```
tubekit-mcp/
├── pyproject.toml              # uv-managed; deps: fastmcp~=3.3, mcp>=1.27,
│                               # google-api-python-client (pinned major),
│                               # pydantic>=2, structlog, opentelemetry-*,
│                               # alembic, cryptography
├── README.md
├── docker-compose.demo.yml
├── Makefile                    # demo-stack-up, test, lint, type, audit-verify
├── alembic.ini
├── migrations/                 # Alembic
│
├── src/tubekit/
│   ├── __init__.py
│   ├── config.py               # pydantic-settings, all TUBEKIT_* env vars
│   ├── server.py               # shared composition root
│   │
│   ├── models/                 # Pydantic schemas (input/output/error/config)
│   │   ├── compliance.py       # Severity, Action, Suggestion, Violation, ComplianceReport
│   │   ├── envelope.py         # ToolResult discriminated union, ToolError, ErrorCode
│   │   ├── video.py            # VideoMetadata, VideoMetadataPatch
│   │   ├── config.py           # ChannelConfig, TokenScope
│   │   └── tools/              # one file per tool, input + output models
│   │
│   ├── oauth/                  # TokenStore Protocol + 3 implementations
│   │   ├── store.py
│   │   ├── sqlite_fernet.py
│   │   ├── oracle_vault.py     # v1.1 production-only
│   │   ├── in_memory.py        # tests
│   │   └── bootstrap.py        # D12 installed-app + device-code + web flows
│   │
│   ├── audit/
│   │   ├── log.py              # append, build row_hash
│   │   ├── verify.py           # chain verify, segment-aware
│   │   ├── seal.py             # sealing
│   │   └── events.py           # event_type slugs + payload schemas
│   │
│   ├── compliance/
│   │   ├── registry.py         # @rule decorator + registry
│   │   ├── builtin.py          # the 7 MVP rules
│   │   └── manifest.py         # YAML/JSON exporter
│   │
│   ├── ratelimit/
│   │   ├── ledger.py           # quota_ledger + quota_buckets ops
│   │   ├── buckets.py          # bucket_key resolution, reset (LA tz)
│   │   └── costs.py            # TOOL_QUOTA_COST constants
│   │
│   ├── idempotency/
│   │   └── ledger.py           # idempotency_ledger, conflict detection
│   │
│   ├── telemetry/
│   │   ├── setup.py            # OTel provider configuration
│   │   ├── safe_attrs.py       # SafeAttributes + redaction
│   │   └── log_config.py       # structlog with trace correlation
│   │
│   ├── upstream/
│   │   ├── youtube_client.py   # google-api-python-client wrapper, single retry
│   │   └── analytics_client.py
│   │
│   ├── services/               # pure business logic (no FastMCP imports)
│   │   ├── upload.py
│   │   ├── thumbnail.py
│   │   ├── metadata.py
│   │   ├── status.py
│   │   ├── analytics.py
│   │   ├── listing.py
│   │   └── compliance.py
│   │
│   ├── tools/                  # FastMCP @mcp.tool thin wrappers
│   │   ├── validate_compliance.py
│   │   ├── upload_video.py
│   │   ├── set_thumbnail.py
│   │   ├── update_metadata.py
│   │   ├── get_video_status.py
│   │   ├── get_analytics.py
│   │   └── list_my_videos.py
│   │
│   ├── transport/
│   │   ├── stdio_main.py       # tubekit-mcp-stdio entry
│   │   ├── http_main.py        # tubekit-mcp-http entry
│   │   └── auth_middleware.py  # Bearer token validation, scope check, per-token rate limit
│   │
│   └── cli/                    # `tubekit` CLI
│       ├── __main__.py
│       ├── auth.py             # issue/list/show/revoke/rotate, setup-channel, init-master-key, rotate-master-key
│       ├── audit.py            # verify, export, seal
│       ├── compliance.py       # list, manifest, test
│       ├── quota.py            # status
│       └── channels.py         # list, show
│
├── tests/
│   ├── unit/
│   │   ├── audit/              # hash chain, canonical JSON, triggers
│   │   ├── compliance/         # each rule + ComplianceReport
│   │   ├── ratelimit/          # atomic decrement, LA reset, soft warning
│   │   ├── idempotency/        # replay match + conflict
│   │   ├── oauth/              # InMemoryTokenStore, encryption round-trip
│   │   ├── envelope/           # discriminated union, error code coverage
│   │   └── telemetry/          # SafeAttributes redaction
│   │
│   ├── integration/            # tools end-to-end with InMemoryTokenStore
│   │   ├── conftest.py         # FastMCP test client + responses/httpx-mock
│   │   ├── test_upload_video.py
│   │   ├── test_idempotency_flow.py
│   │   ├── test_compliance_self_correct.py
│   │   ├── test_quota_exhaustion.py
│   │   └── test_auth_middleware.py
│   │
│   └── e2e/                    # opt-in; gated by env vars
│       ├── README.md           # describes setup: real test channel,
│       │                       # privacyStatus=private, notifySubscribers=false
│       └── test_real_upload.py
│
├── docs/
│   ├── adr/
│   │   └── 0001-design.md      # this document
│   ├── runbooks/
│   │   ├── master-key-rotation.md
│   │   ├── state-db-backup.md
│   │   ├── audit-verify.md
│   │   └── oauth-bootstrap.md
│   ├── grafana/                # provisioned dashboards JSON
│   └── INDEX.md                # for /review-documentation
│
├── rules/                      # generated by `tubekit compliance manifest`
│   └── youtube_2026.yaml       # committed snapshot
│
├── channels/                   # ChannelConfig registry
│   └── example.toml            # example, real configs in ~/.config/tubekit/channels/
│
└── .env.example
```

---

## 5. Glossary

> Canonical terms used throughout the codebase, ADR, and runbooks. Any
> deviation in code is a bug.

| Term | Definition |
|---|---|
| **bucket_key** | String identifying a physical quota bucket. Format `"gcp-<project>#data"` or `"gcp-<project>#analytics"`. Channels with the same `gcp_project_id` share the same `#data` bucket. (D5) |
| **channel_alias** | Human-readable, mutable name for a YouTube channel in the `channels/` registry (e.g. `"alpha"`, `"beta"`). Used as the `channel:` argument in tool calls. (D1) |
| **channel_id** | YouTube's immutable channel ID (`UCxxx...`). Persisted alongside `channel_alias` in audit and telemetry to survive alias renames. (D1) |
| **token_id** | Short ULID identifying an API token. Used in audit logs and span attributes. **NEVER** the plain token. (D7) |
| **idempotency_key** | Opaque client-provided string (length 8..128) that the client uses to mark "this is the same logical upload". Server caches `(channel, key) → (video_sha256, result)` for 24h. (D6) |
| **gcp_project_id** | Google Cloud project that owns the OAuth client credentials and is the unit Google charges quota against. Declared per channel. (D5) |
| **master_key** | 32-byte Fernet key at `~/.config/tubekit/master.key` (mode 0600) used to encrypt refresh tokens in `SqliteFernetTokenStore`. (D2) |
| **genesis row** | The first row of the audit-log hash chain, with `prev_hash = "0" * 64`. Constant `GENESIS_PREV_HASH`. (D3) |
| **hash chain** | Tamper-evident sequence: `row_hash = sha256(prev_hash || seq || ts || event_type || attribution || canonical_payload)`, where `attribution` is the canonical-JSON of `actor_type`/`actor_id`/`channel_alias`/`channel_id` (folded in so re-attribution is detectable; audit #2). Verifiable by `tubekit audit verify`. (D3) |
| **dedup key** | Synonym for `idempotency_key`. The two terms are interchangeable in code and docs; prefer `idempotency_key` in identifiers. (D6) |
| **quota unit** | The integer cost charged against a `bucket_key` by a tool call, per Google's documented per-method costs (`TOOL_QUOTA_COST` table in D5). |

---

## 6. Open Questions

> Decisions deferred because the right answer needs operational evidence,
> not a-priori reasoning. Tracked separately from §8 (Out of Scope).

### 6.1 SQLite backup strategy in production

Options under consideration: hourly `VACUUM INTO` snapshot to an Oracle
Object Storage bucket, vs Litestream replication, vs systemd timer + `sqlite3
.backup`. To be resolved after a first month of prod data sizing.
Owner: ops.

### 6.2 Logging sink: file with rotation vs journald

Local dev clearly prefers `stdout → tee → file with logrotate`. Oracle
prod is less obvious: journald gives free retention and `journalctl -u`
correlation, but losing structured JSON ergonomics for ad-hoc `jq`
queries. Defer until the demo dashboards are in place and we know whether
logs are still the primary debugging surface.

### 6.3 Tool-schema versioning across server releases

When a tool's input/output schema evolves between server versions, how do
we communicate that to the calling LLM? Candidates: (a) semantic version
in `tools/list` per tool; (b) breaking changes require a new tool name
(`upload_video_v2`); (c) MCP-level protocol negotiation. No urgency until
the first incompatible change.

### 6.4 `google-api-python-client` major-version pinning

`google-api-python-client` has had silent behaviour changes across major
versions (notably retry defaults). MVP pins `google-api-python-client~=2`
and isolates all usage behind `tubekit.upstream.youtube_client`. Open:
should we pin minor too, and what is the upgrade cadence policy?

### 6.5 Long-horizon SQLite growth strategy

With sealing as export-only, `audit_events` grows monotonically. At what
row count (10 M? 100 M?) does append latency or `state.db` size become a
real concern, and what is the migration path (separate DB per
calendar year? PostgreSQL backend behind the same hash-chain invariant?)?
Defer until first month of prod data sizing alongside §6.1.

---

## 7. Consequences

### 7.1 Positive

- **Every differentiator has a code artifact** — CLI command, dashboard, or
  test — that demonstrates it.
- **Multi-tenant from day 1.** Channel isolation is structural, not
  retrofitted. Adding a third channel is a config change, not a
  code change.
- **Errors are data.** The LLM client can self-correct against
  `ComplianceReport` and back off against `QuotaExceededError`. Demos very
  well.
- **Observability matches production expectations.** Trace + metric +
  correlated log is the table stakes that most side projects skip.
- **Auditable.** `tubekit audit verify` is a single command that proves
  no row of the log has been altered. Cryptographic, not just
  procedural.

### 7.2 Costs accepted

- **Master key managed manually for MVP.** Backup is a runbook, not an
  automation. Vault backend (D2) is the v1.1 hardening path.
- **Audit verify is O(N) until sealing kicks in.** At ≥ 1 M rows verify
  is a 1–2 s operation; sealing automation is v1.1.
- **Per-token rate limit is in-process, not durable.** The shipped
  `_SlidingWindow` lives in memory (D7 note 7): it resets on restart and does
  not coordinate across workers. Acceptable for the single-worker demo scale;
  v1.1 may move it to a shared/persistent token bucket (audit #15).
- **FastMCP 3.x lock-in.** Mitigated by the `services/` ↔ `tools/`
  split; not eliminated.

### 7.3 Risks identified

| Risk | Mitigation |
|---|---|
| Master key loss = refresh tokens unrecoverable for all channels | Documented runbook (`docs/runbooks/state-db-backup.md`) prescribes joint backup of `state.db` + `master.key`. OAuth re-bootstrap (D12) is the recovery. |
| FastMCP / MCP SDK CVEs (e.g. April 2026 OX Security disclosure) | Pinned to patched line (`fastmcp~=3.3`, `mcp>=1.27`); Dependabot watches the advisory feed. |
| YouTube AI / compliance policy changes (e.g. mandatory new disclosures, deprecation of metadata fields) | Rules-as-code in `compliance/builtin.py` means a policy change is a PR + `tubekit compliance manifest` re-export, not a redeploy of business logic. |
| YouTube API breaking changes | All upstream calls funnel through `tubekit.upstream.youtube_client`; the surface to update is small and testable. |
| SQLite write contention under multiple HTTP workers | WAL mode + serialized writes acceptable for MVP single-worker; v1.1 migration path to per-bucket Redis ledger is open. |
| Public demo token abuse | Per-token rate limit + token expiry + token-level audit attribution + IP /24 prefix in logs. |

---

## 8. Out of Scope (v1.1+)

> Explicitly **not** part of MVP. Listed so they cannot accidentally creep in.

- **Tools:** `schedule_publish`, `get_channel_stats`, `read_comments`.
- **TokenStore:** `OracleVaultTokenStore` implementation (the protocol is
  defined; only the impl is deferred).
- **Audit sealing automation** (manual `tubekit audit seal` only).
- **Plug-in compliance rules** (`~/.config/tubekit/rules/*.py` autoload).
- **OAuth client-credentials grant for HTTP auth** (per-caller API tokens
  cover the MVP need).
- **Web UI** for audit / quota / channels.
- **Hot-reload of `channels/` registry** (restart required).
- **Multi-worker HTTP** (single process MVP).

---

## 9. References

- [Model Context Protocol — specification](https://spec.modelcontextprotocol.io/)
- [FastMCP — `jlowin/fastmcp` repository](https://github.com/jlowin/fastmcp)
- [FastMCP 3.0 — Mostly Harmless](https://jlowin.dev/blog/fastmcp-3)
- [Official MCP Python SDK — `modelcontextprotocol/python-sdk`](https://github.com/modelcontextprotocol/python-sdk)
- [YouTube Data API v3 — quota costs](https://developers.google.com/youtube/v3/determine_quota_cost)
- [YouTube Analytics API — quota](https://developers.google.com/youtube/analytics/quota)
- [Google OAuth 2.0 — Device Authorization Grant](https://developers.google.com/identity/protocols/oauth2/limited-input-device)
- [OpenTelemetry Python — semantic conventions](https://opentelemetry.io/docs/specs/semconv/)
