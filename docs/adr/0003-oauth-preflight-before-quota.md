# ADR 0003 — Canonical service precondition order: OAuth pre-flight before quota

**Status:** Accepted
**Date:** 2026-06-16
**Authors:** sriera
**Supersedes:** —
**Amends:** ADR 0001 D5 (rate limiting), D6 (idempotency)
**Related:** PR #20 (initial oauth-before-quota for upload/metadata), PR #24
(`services/_common.py` extraction + Protocol typing); audit findings #3 and #14
(2026-06-15).

---

## 1. Context

Every metered tool runs the same preconditions before doing upstream work:
resolve the channel, confirm the OAuth grant is live, and charge YouTube quota.
The **order is load-bearing**: if quota is decremented before the OAuth liveness
check, a channel whose grant has been revoked still **burns quota** on a call
that cannot succeed — and `upload_video` charges 1600 units, so the loss is
material.

This ordering was introduced ad hoc in PR #20 but reached only `upload_video`
and `update_metadata`. The 2026-06-15 audit found that **4 of 6 services**
(`thumbnail`, `status`, `listing`, `analytics`) still charged quota *before* the
OAuth check (finding #3). The root cause (finding #14) was structural: the
resolve/preflight/quota blocks were **copy-pasted** across six services with no
shared helper, so the invariant drifted silently — and `ServiceDeps` typed the
service modules as bare `ModuleType`, so `mypy --strict` could not catch it.

## 2. Decision

Centralize the preconditions in `services/_common.py` as three composable,
side-effect-disciplined helpers, called by **every** metered service in this
fixed order:

```python
cfg     = resolve_channel(deps, channel)        # -> ValidationError
oauth_preflight(deps, cfg, live_probe=...)       # -> ChannelOAuthExpired
outcome = charge_quota(deps, cfg, tool=...)      # -> QuotaExceeded
```

1. **`resolve_channel`** maps any registry lookup failure to a single
   `VALIDATION_ERROR` carrying the offending alias.
2. **`oauth_preflight`** raises `ChannelOAuthExpired` when the grant is not live.
   A *missing* stored credential is always treated as expiry. `live_probe=True`
   (used by `upload_video`, the 1600-unit risk) additionally refreshes the grant
   against Google's OAuth **token endpoint** — the same **zero-quota** probe
   `check_oauth` uses — so a stored-but-dead grant is caught before any quota is
   spent. Read tools (1-unit) leave `live_probe` off: the round-trip is not worth
   it and the upstream Data call refreshes the grant itself.
3. **`charge_quota`** seeds the bucket and atomically decrements the tool's cost
   (ADR 0001 D5), raising `QuotaExceeded` when empty.

Each helper raises a domain exception mapped **once** by
`services.errors.to_tool_error` (ADR 0001 D8). To stop the drift recurring,
PR #24 also annotated `ServiceDeps` with `typing.Protocol` (zero runtime change)
so `mypy --strict` now verifies dispatch — the blind spot that allowed #3.

## 3. Consequences

**Positive.** The OAuth-before-quota invariant is defined in exactly one place
and shared by all six metered services; a future reorder is a single, reviewable
change rather than six copy-paste sites. A dead grant no longer burns quota. The
Protocol typing makes a regression visible to CI.

**Costs accepted.** `upload_video`'s `live_probe` adds one OAuth token-endpoint
round-trip per upload (zero quota, milliseconds) — justified by the 1600-unit
exposure. **Known residual:** `upload_video` charges quota (step 4) before
`insert_video` (step 5); a transient upstream 5xx after the decrement is **not
refunded**, so the local ledger can over-count vs Google's real consumption.
This is accepted (the alternative — compensating negative ledger entries — adds
correctness surface for a rare, self-healing-at-reset case); the upstream-failure
test asserts the current behaviour. Documented here so it is a known trade, not a
silent bug.

## 4. Alternatives rejected

- **Keep per-service inline blocks.** This is exactly what drifted (#3). Rejected.
- **Compensating refund on transient pre-insert 5xx.** Deferred — adds ledger
  mutation paths for a bounded, daily-resetting over-count. Revisit if quota
  accounting needs to be exact.
