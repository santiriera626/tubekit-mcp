# Runbook — Master-key rotation (ADR D2)

Rotates the Fernet master key that encrypts every channel's OAuth refresh token
at rest. Re-encrypts all stored credentials under a new key in a single
transaction, emitting one `oauth.master_key_rotated` audit row per channel. No
plain secret ever touches a log, audit row, or span — only fingerprints
`sha256(secret)[:8]`.

## When to run

- Suspected key compromise or routine annual rotation.
- After offboarding anyone who had filesystem access to `master.key`.

## Preconditions

- The current `master.key` and `state.db` are present and paired.
- `tubekit audit verify` exits 0 (a healthy chain before mutation).
- A maintenance window: the HTTP service is stopped (mutating writes must not
  race the re-encrypt transaction).

## Procedure

1. Stop the HTTP service so no token rotation/issue races the re-encrypt.

   ```bash
   systemctl --user stop tubekit-mcp-http
   ```

2. Back up the current (old) master key offline **before** any mutation, so a
   rollback is always possible:

   ```bash
   cp ~/.config/tubekit/master.key ~/.config/tubekit/master.key.bak
   ```

3. Re-encrypt every credential row under a freshly generated key in one
   transaction. `rotate-master-key` generates the new key at `--new-key-file`,
   re-encrypts all rows, and **promotes it into place** over the live
   `master.key` itself — there is no manual key-swap step. It emits one
   `oauth.master_key_rotated` audit row per channel, carrying the credential's
   `token_fp` and the total `rows_rotated` (never the plaintext token). The
   fingerprint is taken over the plaintext refresh token, so it does **not**
   change here — this is not an `old_fp -> new_fp` transition like
   `oauth.token_refreshed`; nothing about the grant changes, only the key it sits
   under:

   ```bash
   tubekit auth rotate-master-key --new-key-file /tmp/master.key.new
   ```

4. **Verify before deleting anything.** `/tmp/master.key.new` is, at this point,
   the only other copy of the material the database now needs. Confirm the live
   key actually decrypts a credential first:

   ```bash
   tubekit channels show <alias> --channels-dir ~/.config/tubekit/channels
   # `stored_scopes` + `token_fp` printed => the live key decrypts. Only now:
   rm -f /tmp/master.key.new
   ```

   If that prints `(no stored grant / state db unavailable)` for a channel you
   know is bootstrapped, **stop** and go to Rollback. Do not delete the file.

5. Restart and verify a real refresh succeeds. **Do not use `/healthz` for this**
   — it only reports whether a credential exists (`oauth_grant_stored`), which
   stays `true` even if the rotation left the ciphertext undecryptable. Two
   checks that do prove it:

   ```bash
   # No server and no Bearer needed — this decrypts each grant under the live key:
   tubekit channels show <alias> --channels-dir ~/.config/tubekit/channels
   # Or, with the server up and a token whose scope covers the channels
   # (/healthz returns liveness only without one):
   systemctl --user start tubekit-mcp-http
   curl -s -H "Authorization: Bearer $TUBEKIT_ADMIN_TOKEN" \
     localhost:8080/healthz | jq '.channels'
   ```

## Rollback

**Which key to restore depends on how far the command got. Restoring the wrong
one destroys every credential.** The re-encrypt and the key promotion are two
separate atomic steps, so read the output before touching anything:

| What you saw | State | What to do |
|---|---|---|
| The command failed and did **not** print `re-encrypted N credential row(s)` | The transaction rolled back. Database and `master.key` are both still the OLD key. | Nothing. Investigate and re-run. |
| It printed `re-encrypted …` and exited 0 | Database and `master.key` are both the NEW key. | Nothing — verify per step 4. |
| It printed `re-encrypted …` and then failed | The database is under the NEW key; the promotion may not have landed. | **Promote `--new-key-file` again.** Never restore `master.key.bak`. |
| You do not know / the machine died mid-command | Unknown. | Treat as the row above: try the NEW key first. |

Check which key is live without guessing:

```bash
tubekit channels show <alias> --channels-dir ~/.config/tubekit/channels
# prints stored_scopes + token_fp => the key at master_key_path decrypts.
```

If it does not decrypt, promote the new key and re-check:

```bash
install -m 600 /tmp/master.key.new ~/.config/tubekit/master.key
tubekit channels show <alias> --channels-dir ~/.config/tubekit/channels
```

> **Restoring `master.key.bak` over a database already re-encrypted is
> unrecoverable.** `master.key.bak` is the OLD key; every row would then fail to
> decrypt (`InvalidToken` per channel), and if `/tmp/master.key.new` has been
> deleted the only material that could read them is gone. Recovery is a full
> interactive OAuth re-consent for every channel. This is why step 4 verifies
> before deleting, and why `master.key.bak` is only the right answer when the
> re-encrypt never committed.

Keep `master.key.bak` until a full refresh cycle has succeeded against the new
key, then delete it.

## Invariant

Plain refresh tokens and key material never appear in logs, audit rows, or
telemetry — only fingerprints `sha256(secret)[:8]`. The audit chain records one
`oauth.master_key_rotated` row per channel, so the rotation is provable —
including *when* a compromise window was closed — without exposing any secret.

Confirm the trail landed:

```bash
sqlite3 "$TUBEKIT_STATE_DB_PATH" \
  "SELECT seq, channel_alias, payload_json FROM audit_events
   WHERE event_type = 'oauth.master_key_rotated' ORDER BY seq DESC LIMIT 10;"
tubekit audit verify        # must still exit 0
```

An absent row where a rotation was performed is itself a finding: the command
appends the rows only after the re-encrypt transaction commits, so no rows plus
a mutated database means the rotation did not go through this code path.
