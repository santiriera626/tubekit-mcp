"""`tubekit db` — schema bootstrap for installs without a repo checkout.

Alembic is the single source of schema truth (no ``create_all`` anywhere), and
a wheel user has no ``alembic.ini`` and no repo ``migrations/`` directory. The
migrations ship inside the package (``tubekit/migrations``); this sub-app
builds the Alembic config programmatically from that location, so
``pip install tubekit-mcp && tubekit db upgrade`` is a complete bootstrap.
The DB path comes from ``TUBEKIT_STATE_DB_PATH`` exactly as the server reads
it (``migrations/env.py`` derives the URL from :class:`tubekit.config.Settings`).
"""

from __future__ import annotations

import sys
from importlib.resources import files

import typer
from alembic import command
from alembic.config import Config

app = typer.Typer(no_args_is_help=True, help="Database schema (Alembic)")


def _alembic_config() -> Config:
    # No .ini involved: config_file_name stays None, so env.py skips fileConfig
    # and only reads Settings for the URL. The script location is resolved from
    # the installed package, never from the current working directory. stdout is
    # bound at CALL time — Config's default captures sys.stdout at import, which
    # bypasses any runner/redirect wrapping the command.
    cfg = Config(stdout=sys.stdout)
    cfg.set_main_option("script_location", str(files("tubekit") / "migrations"))
    return cfg


@app.command("upgrade")
def upgrade() -> None:
    """Apply all pending migrations (``alembic upgrade head``). Idempotent."""
    command.upgrade(_alembic_config(), "head")
    typer.echo("schema is at head.")


@app.command("current")
def current() -> None:
    """Show the schema revision the database is at."""
    command.current(_alembic_config(), verbose=False)
