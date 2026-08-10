"""`tubekit auth` CLI: master key, channel OAuth bootstrap, API tokens.

ADR D2 (init/rotate master key), D12 (setup-channel), D7 (issue/list/show/
revoke/rotate). Secrets are shown at most once; fingerprints elsewhere.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer

from tubekit.api_tokens import (
    issue_token,
    list_tokens,
    revoke_token,
    rotate_token,
    show_token,
)
from tubekit.config import Settings
from tubekit.db import make_engine
from tubekit.oauth.bootstrap import normalize_scopes, setup_channel
from tubekit.oauth.master_key import generate_master_key, load_master_key
from tubekit.oauth.sqlite_fernet import (
    RotationAuditIncomplete,
    SqliteFernetTokenStore,
    rotate_master_key,
)

app = typer.Typer(no_args_is_help=True, help="Master key, channels, and API tokens")


@app.command("init-master-key")
def init_master_key() -> None:
    """Create the Fernet master key (mode 0600) if it does not exist."""
    path = Path(Settings().master_key_path)
    try:
        generate_master_key(path)
    except FileExistsError:
        typer.echo(f"master key already exists at {path}; leaving it untouched.")
        return
    typer.echo(f"master key created at {path} (mode 0600).")


@app.command("rotate-master-key")
def rotate_master_key_cmd(
    new_key_file: Annotated[
        Path, typer.Option("--new-key-file", help="Path to write the new key")
    ],
) -> None:
    """Re-encrypt every credential row with a freshly generated master key."""
    settings = Settings()
    live = Path(settings.master_key_path).expanduser()
    old_fernet = load_master_key(Path(settings.master_key_path))
    generate_master_key(new_key_file)
    new_fernet = load_master_key(new_key_file)
    engine = make_engine(settings.state_db_path)
    try:
        count = rotate_master_key(
            engine,
            old_fernet=old_fernet,
            new_fernet=new_fernet,
            # The commit is the point of no return: promote the key file BEFORE
            # the per-credential audit rows, each of which can fail on its own
            # write transaction and must not strand an old key over a new table.
            on_committed=lambda: _promote_master_key(new_key_file, live),
        )
    except RotationAuditIncomplete as exc:
        typer.echo(
            f"re-encrypted {exc.rotated} credential row(s) and promoted the new master key.\n"
            f"WARNING: only {exc.appended}/{exc.rotated} audit row(s) were appended "
            f"(cause: {exc.__cause__}).\n"
            "The rotation itself is COMPLETE and the live key matches the table — "
            "do NOT restore the old key.\n"
            "Investigate the audit failure, then attest the rotation "
            "(`tubekit audit verify` and re-check writer contention)."
        )
        raise typer.Exit(code=1) from exc
    typer.echo(f"re-encrypted {count} credential row(s) with the new master key.")


def _promote_master_key(source: Path, dest: Path) -> None:
    """Move ``source`` over the live master key atomically (audit #3).

    This runs AFTER the re-encrypt has committed the whole table under the new
    key, so the window between the two is the dangerous part. ``shutil.copyfile``
    opened ``dest`` truncated and copied block by block: a SIGKILL, an OOM-kill, a
    Ctrl-C or a full disk in that window left master.key holding the old key, or a
    truncated prefix of the new one, while the database was already committed
    under the new one. The operator then saw the command fail and applied the
    documented rollback — restore ``master.key.bak``, i.e. the OLD key — over a
    database that only the new key can read, and the next runbook step deleted the
    new key. Every refresh token for every channel, permanently unreadable.

    Writing to a sibling temporary and renaming makes the live key ENTIRELY the
    old one or ENTIRELY the new one, never anything in between. ``O_EXCL`` with
    mode 0600 means the material never sits at a permissive mode, and the fsync
    puts the bytes on disk before the rename publishes them.
    """
    tmp = dest.with_name(dest.name + ".promoting")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp.unlink(missing_ok=True)
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, source.read_bytes())
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.replace(tmp, dest)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


@app.command("setup-channel")
def setup_channel_cmd(
    alias: Annotated[str, typer.Argument(help="Channel alias (e.g. 'alpha')")],
    channel_id: Annotated[str, typer.Option("--channel-id", help="YouTube channel id (UCxxx)")],
    gcp_project: Annotated[str, typer.Option("--gcp-project", help="GCP project id")],
    client_secrets: Annotated[
        Path, typer.Option("--client-secrets", help="client_secret.json path")
    ],
    scopes: Annotated[str, typer.Option("--scopes", help="Comma-separated OAuth scopes")],
    device_code: Annotated[
        bool, typer.Option("--device-code", help="Headless device-code flow")
    ] = False,
    web: Annotated[
        bool,
        typer.Option(
            "--web",
            help="Headless web flow with manual code paste; the only flow that "
            "shows the Brand Account chooser (bootstraps brand channels)",
        ),
    ] = False,
) -> None:
    """Run interactive OAuth bootstrap and persist the refresh token."""
    if web and device_code:
        typer.echo("choose at most one of --web and --device-code, not both.")
        raise typer.Exit(code=1)
    settings = Settings()
    engine = make_engine(settings.state_db_path)
    fernet = load_master_key(Path(settings.master_key_path))
    store = SqliteFernetTokenStore(engine, fernet)
    result = setup_channel(
        engine=engine,
        store=store,
        channel_alias=alias,
        channel_id=channel_id,
        gcp_project_id=gcp_project,
        client_secrets_path=client_secrets,
        scopes=normalize_scopes([s.strip() for s in scopes.split(",") if s.strip()]),
        device_code=device_code,
        web=web,
    )
    typer.echo(f"channel '{result.channel_alias}' bootstrapped via {result.flow}.")
    typer.echo(f"token_fp: {result.token_fp}")  # NEVER the refresh token


@app.command("issue")
def issue(
    name: Annotated[str, typer.Option("--name")],
    channels: Annotated[str, typer.Option("--channels", help="Comma list or '*'")],
    tools: Annotated[str, typer.Option("--tools", help="Comma list or '*'")],
    description: Annotated[str | None, typer.Option("--description")] = None,
    rate_limit_per_min: Annotated[int | None, typer.Option("--rate-limit-per-min")] = None,
    rate_limit_per_day: Annotated[int | None, typer.Option("--rate-limit-per-day")] = None,
    expires_at: Annotated[int | None, typer.Option("--expires-at", help="Unix seconds")] = None,
) -> None:
    """Issue an API token and print the plain value exactly once."""
    engine = make_engine(Settings().state_db_path)
    issued = issue_token(
        engine,
        name=name,
        allowed_channels=[c.strip() for c in channels.split(",")],
        allowed_tools=[t.strip() for t in tools.split(",")],
        description=description,
        rate_limit_per_min=rate_limit_per_min,
        rate_limit_per_day=rate_limit_per_day,
        expires_at=expires_at,
    )
    typer.echo(f"token_id: {issued.token_id}")
    typer.echo("This token will NOT be shown again. Copy it now.")
    typer.echo(issued.plain)


@app.command("list")
def list_cmd() -> None:
    """List API tokens (metadata only — never the plain token)."""
    engine = make_engine(Settings().state_db_path)
    for rec in list_tokens(engine):
        state = "revoked" if rec.revoked_at is not None else "active"
        typer.echo(
            f"{rec.token_id}  {rec.name}  [{state}]  channels={rec.scope.allowed_channels}"
        )


@app.command("show")
def show(token_id: Annotated[str, typer.Argument()]) -> None:
    """Show one token's metadata (never the plain)."""
    engine = make_engine(Settings().state_db_path)
    rec = show_token(engine, token_id)
    if rec is None:
        typer.echo(f"no token with id {token_id}")
        raise typer.Exit(code=1)
    state = "revoked" if rec.revoked_at is not None else "active"
    typer.echo(f"token_id: {rec.token_id}")
    typer.echo(f"name: {rec.name}")
    typer.echo(f"state: {state}")
    typer.echo(f"channels: {rec.scope.allowed_channels}")
    typer.echo(f"tools: {rec.scope.allowed_tools}")
    if rec.revoked_reason:
        typer.echo(f"revoked_reason: {rec.revoked_reason}")


@app.command("revoke")
def revoke(
    token_id: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option("--reason")],
) -> None:
    """Revoke a token."""
    engine = make_engine(Settings().state_db_path)
    if revoke_token(engine, token_id, reason=reason):
        typer.echo(f"revoked {token_id}.")
        return
    # Nothing was updated: say which of the two reasons it was, because during an
    # incident "already revoked" is reassuring and "no such token" means the live
    # one is still out there.
    if show_token(engine, token_id) is None:
        typer.echo(f"no such token: {token_id}", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"{token_id} was already revoked.")


@app.command("rotate")
def rotate(token_id: Annotated[str, typer.Argument()]) -> None:
    """Revoke a token and re-issue with the same scope (plain shown once)."""
    engine = make_engine(Settings().state_db_path)
    issued = rotate_token(engine, token_id)
    typer.echo(f"rotated. new token_id: {issued.token_id}")
    typer.echo("This token will NOT be shown again. Copy it now.")
    typer.echo(issued.plain)
