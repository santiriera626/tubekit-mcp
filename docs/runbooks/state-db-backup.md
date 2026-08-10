# Runbook — state.db backup & restore (ADR D2)

`state.db` (audit chain, OAuth credentials, quota buckets, idempotency ledger,
API tokens) and `~/.config/tubekit/master.key` are a **pair**: the credentials
in the DB are encrypted under the key. Losing either one destroys every refresh
token — recovery then means a full OAuth re-bootstrap (see
`oauth-bootstrap.md`). Always back up both together.

## Backup

Use SQLite's online backup API (WAL-safe). **Never** `cp` a live DB — a plain
copy of a WAL-mode database can be torn and unrecoverable.

```bash
sqlite3 "$TUBEKIT_STATE_DB_PATH" ".backup '/backup/state.db.$(date +%F)'"
cp ~/.config/tubekit/master.key "/backup/master.key.$(date +%F)"
```

Store the key and DB backups with the same retention and access controls.

## Verify a backup

Point the env at the backup pair and verify the chain end to end:

```bash
TUBEKIT_STATE_DB_PATH=/backup/state.db.2026-05-29 \
TUBEKIT_MASTER_KEY_PATH=/backup/master.key.2026-05-29 \
tubekit audit verify
```

Exit 0 means the hash chain is intact. `audit verify` does **not** load the
master key or decrypt anything (the chain references only fingerprints), so it
proves integrity, not decryptability — verify the key separately (step 4 below).

## Restore / recovery

1. Restore **both** files together to their runtime paths.
2. Run `tubekit audit verify` — it must exit 0 before serving traffic (this checks
   chain integrity only; it does not exercise the master key).
3. Confirm the channel registry loads:
   `tubekit channels show <alias> --channels-dir <channels-dir>`.
4. Confirm credentials actually **decrypt** under the restored key:
   `tubekit channels show <alias> --channels-dir <channels-dir>` prints
   `stored_scopes` + `token_fp` only when the stored grant decrypts, and needs
   neither a running server nor a Bearer. (`GET /healthz` reports only
   `oauth_grant_stored` — a row exists — which says nothing about whether it
   decrypts, and is Bearer-gated besides.) A live OAuth refresh (the
   `check_oauth` tool, or an upload pre-flight) is the definitive decrypt check.

If only `state.db` survived (key lost): the audit log is still verifiable
(hashing needs no key), but every refresh token is permanently undecryptable —
re-bootstrap every channel via `tubekit auth setup-channel`.

## Invariant

Backups never contain plaintext secrets — refresh tokens are stored Fernet-
encrypted, and the audit chain references only fingerprints. A backup is useful
only alongside its master key.
