"""compose.prod.yaml must pass through every setting an operator tunes per host.

A `Settings` field is only reachable in production if the deployment file names it:
Compose injects nothing it does not declare, so a value in `APP_DIR/.env` is inert
until an `environment:` entry references it. That gap has now bitten twice, and both
times the field itself was implemented and unit-tested — the wiring was the hole:

- `TUBEKIT_INGEST_MAX_BYTES` pinned every deployment to the 20 GiB default, with no
  way to change it short of editing the image.
- `TUBEKIT_INGEST_UPLOAD_TTL_SECONDS` left the one-time upload token at 3600 s. A
  30.8 GB master died at 77.6 % against a link that needed 77 minutes, and the value
  could not be raised without a code change.

`test_settings.py` asserts the fields read their env vars and passes either way — it
never opens the deployment file. This is the gate that does.
"""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

COMPOSE = pathlib.Path(__file__).resolve().parents[2] / "compose.prod.yaml"

#: Settings an operator must be able to tune per host, with why they cannot be baked
#: into the image. Anything listed here has to appear in the `tubekit` service's
#: environment as a `${VAR...}` reference, not as a hard-coded literal.
PER_HOST_SETTINGS = {
    "TUBEKIT_INGEST_MAX_BYTES": "per-file cap; long-form masters exceed the 20 GiB default",
    "TUBEKIT_INGEST_UPLOAD_TTL_SECONDS": "upload window; a multi-GB PUT outlives 3600 s",
    "TUBEKIT_HTTP_FORWARDED_ALLOW_IPS": "subnet of the external traefik network, host-specific",
}

#: `${VAR}`, `${VAR:-default}` or `${VAR:?message}` — any form Compose resolves from
#: the environment or APP_DIR/.env. A bare `VAR=literal` is exactly the bug.
_REFERENCE = r"\$\{%s(:[-?][^}]*)?\}"


def _environment(service: str) -> list[str]:
    spec = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    env = spec["services"][service]["environment"]
    if isinstance(env, dict):  # Compose accepts both forms
        return [f"{k}={v}" for k, v in env.items()]
    return list(env)


@pytest.mark.parametrize(("name", "reason"), sorted(PER_HOST_SETTINGS.items()))
def test_prod_passes_per_host_setting_through(name: str, reason: str) -> None:
    entries = [e for e in _environment("tubekit") if e.split("=", 1)[0] == name]
    assert entries, f"compose.prod.yaml never passes {name} through ({reason})"
    value = entries[0].split("=", 1)[1]
    assert re.search(_REFERENCE % re.escape(name), value), (
        f"{name} is pinned to the literal {value!r}; the host cannot change it "
        f"from APP_DIR/.env ({reason})"
    )


def test_cli_runner_needs_no_upload_window() -> None:
    """The CLI reads each token's expiry from the ledger, not from the setting.

    `tubekit ingest gc` decides what to reclaim from `token_states` — the `(status,
    expires_at)` the ledger stored when the token was issued — so it stays correct
    whatever the server's current TTL is. Pinned here because the tempting symmetry
    ("same image, same env") would add a variable the CLI never reads.
    """
    names = {e.split("=", 1)[0] for e in _environment("tubekit-cli")}
    assert "TUBEKIT_INGEST_UPLOAD_TTL_SECONDS" not in names
