# Roadmap

Shipped work is summarized here at the release level; the full detail lives in
[`CHANGELOG.md`](../CHANGELOG.md). Planned items are direction, not promises —
ordering and scope may change. Architecture decisions behind them are recorded
as ADRs under [`docs/adr/`](adr/).

## Shipped

- **v0.1.0** — the core platform per [ADR 0001](adr/0001-design.md): compliance
  gate, quota + idempotency ledgers, Fernet-encrypted OAuth store, hash-chained
  audit log, stdio + HTTP transports with per-token Bearer auth, brokered media
  ingest ([ADR 0002](adr/0002-ingest-brokered-upload.md)), and the
  Jaeger/Prometheus/Grafana demo observability stack.
- **v0.2.0** — playlists and a comments inbox (23 tools total), the analytics
  report suite (`get_portfolio_report` / `get_channel_report` /
  `get_video_report`), OAuth-before-quota ordering enforced structurally
  ([ADR 0003](adr/0003-oauth-preflight-before-quota.md)), and two hardening
  sweeps closed with per-finding tests.

## Planned

- **Packaging & distribution** — publish to PyPI and a public container
  registry; today the install path is source-only.
- **Guided channel onboarding** — a step-by-step Google Cloud setup flow
  wrapping `tubekit auth setup-channel`, so creating the GCP project, enabling
  the APIs and downloading `client_secret.json` stops being the hardest step.
- **Multi-worker deployments** — the per-token rate limiter is in-process
  today (documented MVP trade-off, ADR D7): a shared ledger is required before
  running more than one worker. Thread offload for real write concurrency
  belongs to the same effort.
- **Pluggable token-store backends** — the `TokenStore` Protocol ships with
  `sqlite_fernet` and `in_memory`; a cloud secret-manager backend (Vault/KMS
  class) is deferred by design (ADR D2).
- **Quota refund on transient upload failures** — `upload_video` charges quota
  before the upstream call and does not refund on a clearly-transient 5xx
  (accepted residual, ADR 0003 §3).

## Under exploration

- A managed hosted tier (operated instances, web onboarding, key management)
  on top of the self-hosted core.
