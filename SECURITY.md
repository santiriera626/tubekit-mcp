# Security Policy

## Reporting a vulnerability

Please report security vulnerabilities **privately**. Do not open a public
GitHub issue or pull request for a security problem.

Report it privately via GitHub's **Security → Report a vulnerability** on
this repository, including:

- a description of the vulnerability and its impact,
- steps to reproduce (proof-of-concept if possible),
- affected version(s) or commit.

You can expect an acknowledgement within a few days and a coordinated fix and
disclosure timeline.

## Security model — what tubekit-mcp protects

- **OAuth refresh tokens** are stored encrypted at rest with Fernet, under a
  master key held outside the database (`TUBEKIT_MASTER_KEY_PATH`, file mode
  `0600`). Tokens are never logged or printed; only fingerprints are shown.
- **The master key is the root secret.** Anyone with both `state.db` and the
  master key can decrypt stored tokens. Back them up together and protect the
  key file accordingly. Master-key rotation is supported and transactional.
- **The audit log is tamper-evident**: every state-changing call appends a
  hash-chained row (`row_hash = sha256(prev_hash ‖ seq ‖ …)`), verifiable with
  `tubekit audit verify`. Read-only tools are audited on the HTTP transport via
  the auth gate; over stdio they emit no row by design (a read has nothing to
  attribute non-repudiably).
- **The HTTP transport** requires a per-client Bearer API token scoped to
  specific channels and tools, with optional per-token rate limiting. Run it
  behind TLS (reverse proxy). Never expose it unauthenticated.
- **The brokered ingest endpoint** (`PUT`/`HEAD /ingest/{token}`) accepts a
  client-supplied media blob over HTTP (the binary cannot travel over MCP). It
  is **defense-in-depth authenticated**: the `ing_` URL token is a single-use,
  channel-bound, TTL-limited capability minted by `request_ingest_upload`, **and**
  the same per-client Bearer with scope for that channel is still required. The
  body is streamed to a staging area, bounded by the pre-declared `size_bytes`,
  and verified by sha256 before it is atomically published; a mismatch deletes
  the staged bytes. It touches no YouTube quota. See
  [ADR 0002](docs/adr/0002-ingest-brokered-upload.md).

## Out of scope

- Compromise of the host holding the master key / `state.db`.
- Abuse of a validly issued API token within its granted scope.
