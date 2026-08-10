# Runbook — Audit chain verification (ADR D3)

The audit log is a tamper-evident hash chain. Each row stores

```
row_hash = sha256(prev_hash || seq || occurred_at || event_type || attribution || canonical_payload)
```

where `attribution` is the canonical-JSON of `actor_type`/`actor_id`/`channel_alias`/`channel_id`
(folded into the hash so re-attribution of a recorded action is detectable — audit #2),
`canonical_payload` is the canonical-JSON serialization of the event, and the
first row chains from `GENESIS_PREV_HASH`. Any insertion, reordering, edit, or
re-attribution breaks every subsequent `row_hash`. The canonical implementation
is `compute_row_hash` in `src/tubekit/audit/log.py`.

## Verify the chain

```bash
tubekit audit verify
```

`verify` recomputes the chain from genesis and **exits non-zero on the first
divergence**, printing the divergent `seq` so you can locate the tampered or
corrupted row. It is strictly read-only.

For large logs, trust already-sealed segments instead of re-walking from genesis
with `--trust-seals` (it accepts a verified seal as the chain origin), optionally
bounding the scanned window with `--from-seq`/`--to-seq`:

```bash
tubekit audit verify --trust-seals
# optionally bound the scan window as well:
tubekit audit verify --trust-seals --from-seq <seq> --to-seq <seq>
```

`--from-seq` **alone** only windows the SQL scan — it trusts the boundary row
without validating its linkage — so use `--trust-seals` to safely skip sealed
history.

## Verify against the sealed artifacts

`verify` can only ever compare the database with itself: it takes each segment's
master hash out of `payload_json`, i.e. out of the same rows it is auditing. An
attacker who can write `state.db` at the file level — the exact threat the hash
chain exists for, since it bypasses the `RAISE` triggers — therefore holds both
sides of that comparison, and can also truncate the tail or swap in a freshly
migrated database and have `verify` report OK.

The sealed `.zst` artifacts are the outside anchor. `verify-segments` reads them
back and confronts them with the live database:

```bash
tubekit audit verify-segments --dir /path/to/archived-segments
```

Per artifact it checks the `.sha256` sidecar over the compressed bytes,
recomputes every row hash from the row's own components, recomputes the segment
master hash, and reports any row the artifact holds that the database has **lost
or altered**. It exits non-zero on any problem — including finding no artifacts
at all, since a missing segment is one of the failures it exists to catch.

> **Keep the segments off this machine.** An artifact sitting next to `state.db`
> is controlled by whoever controls `state.db`, and then this command proves
> nothing: both sides can be rewritten together. Seal to a directory outside the
> state mount and copy it to separate storage:
>
> ```bash
> tubekit audit seal --from-seq <a> --to-seq <b> --segment-index <n> \
>   --out-dir /var/backups/tubekit-audit
> rsync -a /var/backups/tubekit-audit/ backup-host:/archive/tubekit-audit/
> ```
>
> Then run `verify-segments --dir` against the archived copy, ideally from the
> other host. The `--out-dir` default is `./audit-segments` (deliberately not the
> state directory), but the copy off the box is the part that matters.

## Performance & sealing

- ~100 ms per 10k rows; ~1–2 s per 1M rows.
- Above ~1M rows, periodic sealing is mandatory: `tubekit audit seal` writes a
  `audit.segment_sealed` checkpoint so `--trust-seals` can skip verified history.
- Sealing and `verify-segments` are two halves of one control: sealing without
  ever reading the artifact back is a file that gets written and forgotten.

## Export

```bash
tubekit audit export --from <date> --to <date> --format jsonl   # or csv
```

## Invariant

`verify` never mutates the log. As defense in depth alongside the hash chain,
SQLite `RAISE` triggers (`audit_events_no_update`, `audit_events_no_delete`)
reject any `UPDATE`/`DELETE` on `audit_events` at the database layer, so the
append-only property holds even against a direct SQL writer.

## Re-genesis (chain-format changes)

When a release changes the hashed material (e.g. audit #2 folded `attribution`
into the hash), the new code cannot verify rows written by the old code —
`verify` fails at `seq 1`. The chain must be re-genesised **during the deploy
cutover**, never on a live writer:

1. **Export the old chain with the OLD (still-deployed) code** — it is the last
   code that can read it — and archive the file alongside the state backup:
   ```bash
   docker compose -f compose.prod.yaml run --rm -T tubekit \
     tubekit audit export --from <genesis-date> --to <today> \
     --out /data/audit-chain-pre-regenesis-<date>.jsonl
   ```
2. **Stop the service** (`docker compose -f compose.prod.yaml stop tubekit`) so
   nothing appends between the wipe and the cutover.
3. **Wipe the table.** The append-only triggers block `DELETE` by design, so
   drop them, delete, and recreate them **verbatim from `sqlite_master`**:
   ```python
   trigs = db.execute("SELECT name, sql FROM sqlite_master"
                      " WHERE type='trigger' AND tbl_name='audit_events'").fetchall()
   for name, _ in trigs: db.execute(f"DROP TRIGGER {name}")
   db.execute("DELETE FROM audit_events")
   for _, sql in trigs: db.execute(sql)   # restore verbatim
   db.commit()
   ```
   `seq` derives from `MAX(seq)` (not an autoincrement), so the next event is a
   clean genesis row (`seq 1`, `prev_hash = GENESIS_PREV_HASH`).
4. Deploy the new image; `tubekit audit verify` must report
   `OK: chain verified, 0 row(s) checked.`

Performed on the VPS on 2026-07-10 for the audit-#2 format change (129 rows
exported and archived).
