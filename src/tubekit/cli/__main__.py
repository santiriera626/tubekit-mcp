"""tubekit CLI root (typer): mounts the real sub-apps from each plan."""

from __future__ import annotations

import typer

from tubekit.cli.audit import app as audit_app  # Plan 02
from tubekit.cli.auth import app as auth_app  # Plan 04 (this plan)
from tubekit.cli.channels import app as channels_app  # Plan 04 (this plan)
from tubekit.cli.compliance import app as compliance_app  # Plan 03
from tubekit.cli.db import app as db_app  # schema bootstrap (packaged migrations)
from tubekit.cli.ingest import app as ingest_app  # ingest GC
from tubekit.cli.quota import app as quota_app  # Plan 03
from tubekit.process import harden_file_creation_mask

app = typer.Typer(no_args_is_help=True, add_completion=False, help="tubekit-mcp control CLI")


@app.callback()
def _root() -> None:
    """Narrow the file-creation mask before any subcommand touches the state.

    `audit export` and `audit seal` write plaintext segments of the chain, and
    the auth/channels commands open the same `state.db` the server does.
    """
    harden_file_creation_mask()

app.add_typer(audit_app, name="audit")
app.add_typer(compliance_app, name="compliance")
app.add_typer(quota_app, name="quota")
app.add_typer(auth_app, name="auth")
app.add_typer(channels_app, name="channels")
app.add_typer(ingest_app, name="ingest")
app.add_typer(db_app, name="db")


if __name__ == "__main__":
    app()
