# ADR 0004 — Publish to the MCP Registry via PyPI, not via an OCI image

**Status:** Accepted
**Date:** 2026-08-10
**Authors:** sriera
**Supersedes:** —
**Amends:** —
**Related:** `server.json`, `tests/unit/test_registry_metadata.py`,
the `tubekit-mcp` console-script alias in `pyproject.toml`.

---

## 1. Context

`registry.modelcontextprotocol.io` is the official MCP Registry, run by the MCP
Steering Group with Anthropic, GitHub, Microsoft and PulseMCP behind it. It
matters more than its own traffic: it exposes an unauthenticated read-only REST
API **designed** for other directories to scrape hourly, and `github.com/mcp` is
populated from it and accepts no direct submissions. One publish, several
downstream listings.

Checked on 2026-08-10, this server was absent from it, from PulseMCP, from
mcp.so and from LobeHub. Only Glama had found the repository, on its own crawl.

The registry stores **metadata only, never artifacts**, so a published package
is a hard prerequisite. Five package types are accepted, each with its own proof
of ownership. Two were live options here.

## 2. Decision

**PyPI**, with `runtimeHint: "uvx"` and `stdio` transport.

### 2.1 Why not OCI

The repository already carries a `Dockerfile`, which makes OCI look like the
shorter path — the proof of ownership is a single `LABEL` line. It is not:

- The image is built for **HTTP behind Traefik**. Its `CMD` is
  `tubekit-mcp-http --host 0.0.0.0 --port 8080`, it `EXPOSE`s 8080 and it carries
  a `HEALTHCHECK` that polls `/healthz`. An MCP client launching a local server
  speaks **stdio**, so the registry entry would have to override the command
  through `runtimeArguments` — declaring one thing and running another.
- Nothing publishes the image today. `deploy.yml` builds it on the target host;
  there is no registry between them. OCI would mean a new workflow, a `ghcr.io`
  push, and `packages: write` on a token.
- The distribution is already PyPI-shaped: hatchling, a `readme`, a version, and
  three console scripts. `uv build` succeeds unchanged.

### 2.2 The console-script alias is load-bearing

`uvx <package>` runs the command **named after the package**. This project's
entry points were `tubekit`, `tubekit-mcp-stdio` and `tubekit-mcp-http` — none
of them named `tubekit-mcp`. Published as it stood, the listing would have looked
healthy and `uvx tubekit-mcp` would have answered "executable not found" on every
reader's machine.

`pyproject.toml` now declares `tubekit-mcp = "tubekit.transport.stdio_main:main"`,
verified against the **built wheel's** `entry_points.txt` rather than against the
declaration, because the declaration is not what `uvx` resolves.

### 2.3 Names

The registry namespace is `io.github.santiriera626/tubekit-mcp`, which GitHub
authentication grants automatically; any other prefix is refused at publish time.

On PyPI, `tubekit-mcp` is free. `tubekit` is **taken** by an unrelated project
("A simple Client API for YouTube", v0.1.5), which is a second reason the
distribution name stays as it is.

### 2.4 `websiteUrl` points at the hosted tier, with an attribution label

`https://gatecast.sriera.dev/?ref=mcp-registry`.

`repository` already carries the source URL, so pointing `websiteUrl` at the same
place would waste the field. The hosted tier is the project's website in the
open-core sense, and the README already links it with `?ref=github` (PR #84).

The label is the point. Every directory listing sends readers to the repository,
so without a per-listing label they all arrive as one indistinguishable channel.
A listing's homepage URL is set at submission time and never revisited — it is
labelled then or never.

## 3. Consequences

- ✅ **Published 2026-08-10**, both halves, verified off the APIs rather than off
  the terminal that printed success:

  | | |
  |---|---|
  | PyPI | `tubekit-mcp 0.3.0`, `text/markdown`, `mcp-name` marker present in the description |
  | Registry | `io.github.santiriera626/tubekit-mcp` 0.3.0, one result for `search=tubekit` |

  Then the check that mattered: `uvx --refresh tubekit-mcp` in a clean
  environment — the path a stranger takes. It fetched from PyPI, installed 105
  packages and **ran the command**. Without §2.2's alias, this is precisely where
  it would have answered *executable not found*.

- **The first run fails correctly and presents badly**, and the second half is a
  real finding. Correctly: no master key, so it refuses to start rather than
  inventing one — the property that keeps OAuth tokens encrypted at rest.
  Badly: as an unhandled `MasterKeyMissingError` traceback, so a reader arriving
  from the registry sees fifteen lines of Python and concludes the software is
  broken, and an MCP client that launches it simply watches the process die with
  nothing to show its user. The actionable line already exists
  (`run: tubekit auth init-master-key`); it is buried in a stack trace.

  This is the concrete form of the objection that keeps Cline's marketplace off
  the distribution list, which asks a submitter to confirm they watched a client
  install the server from the README alone. Evidence now, not suspicion.

  Checked before recording it as worse than it is: `~` **is** expanded —
  `master_key._resolve` calls `expanduser`. Only the message prints the
  unresolved path.

- **Publishing to PyPI is irreversible.** A release cannot be deleted, only
  yanked, and the name is claimed permanently.

- **Trusted Publishing is the better mechanism and is deliberately deferred.**
  The publish used an account-scoped API token, used once and revoked in the same
  session. OIDC from GitHub Actions carries no long-lived secret at all and is
  PyPI's own recommendation, but it needs a release workflow that does not exist,
  `id-token: write` on a public repository is permanent, and — decisively — a
  *pending* trusted publisher **does not reserve the name**, while
  `awesome-mcp-servers`, `server.json` and the README were already pointing at
  it. Publishing was the only thing that made the name ours. Revisit at 0.4.0 as
  its own change with its own ADR, so that "how this project releases" is not
  decided as a side effect of unblocking a directory listing.
- The sdist was audited before proposing any of this: 329 files, no `state.db`,
  no `master.key`, no `.env`, no `client_secret*.json`. It does ship the full
  repository — tests, CI workflows, `uv.lock` (481 kB of the 556 kB total),
  runbooks. Not a leak, but larger than it needs to be; narrowing it is a
  separate change and should not ride along with a first publish.
- **The README now carries an HTML comment that is functional, not decorative.**
  `mcp-name: io.github.santiriera626/tubekit-mcp` is how the registry proves
  ownership of the PyPI package, read from the package description. Verified
  present in the built wheel's `METADATA`, with
  `Description-Content-Type: text/markdown`. Removing, rewording or gluing it to
  adjacent text breaks the publish, so a test guards its presence *and* the
  boundary character that follows it.
- Four files must now agree that nothing else forces to agree — `server.json`,
  `pyproject.toml`, `README.md`, and the built distribution. Every mismatch
  fails remotely, at publish time, after PyPI has already taken the version.
  `tests/unit/test_registry_metadata.py` moves each of those failures into CI.
- **`version` appears in three places** (`pyproject.toml` and twice in
  `server.json`). A release now means bumping all three; the test fails
  otherwise. Deriving them would need a build step for a file the registry reads
  verbatim from the repository.
- The README documents the PyPI install, in this same change, as promised — it
  had been claiming *"The package is not yet on PyPI"*, which the publish made
  false. It recommends `uv tool install`, **not** `uvx`: the one-time setup needs
  the `tubekit` CLI to still exist afterwards, and `uvx` throws the environment
  away. It also says outright that the server will not start yet and why, so the
  traceback above is expected rather than alarming — a stopgap for the message,
  not a substitute for fixing it.
- Cline's marketplace is deliberately not being submitted to yet: it asks the
  submitter to confirm they watched Cline install the server from the README
  alone, which today means a Fernet key and a migrated database. A submission
  spends once.
