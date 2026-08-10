# Contributing to tubekit-mcp

Thanks for your interest in improving `tubekit-mcp`. This document covers the
workflow and the quality bar every change must meet.

## Development setup

```bash
git clone https://github.com/santiriera626/tubekit-mcp.git tubekit-mcp && cd tubekit-mcp
uv sync --all-extras        # installs runtime + dev dependencies
make db-upgrade             # creates the local state schema
```

## Quality bar

Every pull request must keep the baseline green. Before pushing, run:

```bash
make lint              # ruff check (must pass with no warnings)
make type              # mypy --strict (must pass clean)
make test              # pytest unit suite
make test-integration  # pytest integration suite
make cov               # coverage report
```

CI runs ruff, mypy `--strict`, a blocking `pip-audit` dependency scan, the
Alembic migration gate (`alembic upgrade head`) and `pytest -m "not e2e"`
(the unit and integration suites together) on every pull request, and it must
be green to merge. Changes that lower coverage of core modules (oauth, audit, ratelimit,
idempotency, compliance) should add tests that cover the new paths.

End-to-end tests that hit the real YouTube API are opt-in and gated by
`TUBEKIT_E2E=1`; they are not run in CI and are not required for a PR.

## Workflow

1. Branch from `main` (`feat/…`, `fix/…`, `chore/…`, `docs/…`).
2. Write a failing test first where it applies, then the implementation.
3. Keep commits focused; write imperative, descriptive commit messages.
4. Open a pull request describing the change and how you verified it.
5. A reviewer merges after CI is green.

## Conventions

- Code, comments and documentation in English.
- No `TODO`/scaffolding in merged code — every function complete.
- Architecture decisions are recorded as ADRs under `docs/adr/`; significant
  design changes should add or update one.
- Never commit secrets, `state.db`, `master.key`, or `.env` files (these are
  gitignored — keep them that way).

## Licensing of contributions

The project is licensed under [FSL-1.1-MIT](LICENSE.md). By submitting a
contribution you agree it is provided under the same license as the project
(inbound = outbound); there is no separate CLA.

## Reporting security issues

Do **not** open a public issue for security vulnerabilities. See
[`SECURITY.md`](SECURITY.md) for the private reporting process.
