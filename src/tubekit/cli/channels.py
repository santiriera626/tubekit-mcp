"""`tubekit channels` CLI: inspect the channel registry (ADR D1)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from tubekit.channels.registry import ChannelRegistry
from tubekit.config import Settings
from tubekit.db import make_engine
from tubekit.oauth import build_token_store

app = typer.Typer(no_args_is_help=True, help="Channel registry inspection")


def _open_token_store() -> object:
    """Open the configured token store (a seam the CLI tests monkeypatch)."""
    settings = Settings()
    engine = make_engine(settings.state_db_path)
    return build_token_store(settings, engine)


def _granted_scopes(alias: str) -> tuple[str, list[str]] | None:
    """``(token_fp, stored_scopes)`` from the stored grant, or ``None``.

    Best-effort: the registry declares the *requested* scopes, but a re-consent
    can widen the granted ones without rewriting the versioned YAML (the
    mismatch once misled a force-ssl diagnosis), so the credential is the closer
    source of truth. It is only as truthful as the bootstrap that wrote it:
    before audit #4 the three OAuth flows discarded Google's `scope` response and
    stored the requested list verbatim, so a credential written by an older
    tubekit still carries what was ASKED for, not what was consented to. That is
    why the label below says `stored`. Any failure to reach the store (no master
    key, no state DB, unbootstrapped channel) degrades to ``None``, never a crash:
    ``channels show`` is a read-only inspection command.
    """
    try:
        store = _open_token_store()
        cred = store.get(alias)  # type: ignore[attr-defined]
    except Exception:
        return None
    if cred is None:
        return None
    return cred.token_fp, cred.scopes


@app.command("list")
def list_cmd(
    channels_dir: Annotated[
        Path, typer.Option("--channels-dir", help="Channel registry directory")
    ],
) -> None:
    """List configured channels (alias and immutable channel_id)."""
    registry = ChannelRegistry.load(channels_dir)
    for alias in registry.aliases():
        cfg = registry.resolve(alias)
        typer.echo(f"{cfg.alias}\t{cfg.channel_id}\tquota={cfg.quota_per_day}")


@app.command("show")
def show(
    alias: Annotated[str, typer.Argument()],
    channels_dir: Annotated[
        Path, typer.Option("--channels-dir", help="Channel registry directory")
    ],
) -> None:
    """Show one channel's full configuration."""
    registry = ChannelRegistry.load(channels_dir)
    if alias not in registry.aliases():
        typer.echo(f"unknown channel alias: {alias}")
        raise typer.Exit(code=1)
    cfg = registry.resolve(alias)
    typer.echo(f"alias: {cfg.alias}")
    typer.echo(f"channel_id: {cfg.channel_id}")
    typer.echo(f"gcp_project_id: {cfg.gcp_project_id}")
    typer.echo(f"quota_per_day: {cfg.quota_per_day}")
    # The registry-declared scopes (what setup-channel was asked for) vs the scopes
    # the stored grant actually carries — shown side by side so a mismatch after a
    # re-consent is obvious.
    typer.echo(f"oauth_scopes (registry): {cfg.oauth_scopes}")
    granted = _granted_scopes(alias)
    if granted is None:
        typer.echo("stored_scopes: (no stored grant / state db unavailable)")
    else:
        token_fp, scopes = granted
        # Labelled `stored`, not `granted`: a credential written before audit #4
        # holds the list that was REQUESTED at bootstrap, because the flows threw
        # Google's `scope` response away. Calling that "granted" is what let an
        # operator read a scope Google had refused and go looking for the 403
        # somewhere else entirely. Re-run `auth setup-channel` to write a grant
        # that reflects the real consent.
        typer.echo(f"stored_scopes: {scopes}")
        typer.echo(f"token_fp: {token_fp}")
