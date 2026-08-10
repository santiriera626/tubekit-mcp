"""`tubekit ingest gc`.

Reclaim brokered-ingest disk on the VPS: orphan ``.part`` files from upload
tokens that were never resumed, and published media older than the retention
window. Dry-run by default — prints what it *would* delete; pass ``--apply`` to
actually remove. Intended to run from a systemd timer / cron on the host (the
runbook wires the schedule).
"""

from __future__ import annotations

import typer
from rich.console import Console
from sqlalchemy.engine import Engine

from tubekit import clock
from tubekit.config import Settings
from tubekit.db import make_engine
from tubekit.ingest import ledger
from tubekit.services.ingest_gc import GcReport, apply_gc, collect_gc_targets

app = typer.Typer(no_args_is_help=True, help="Brokered ingest maintenance")
_console = Console(width=200)


def _human(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"  # pragma: no cover - loop always returns first


def _print_plan(report: GcReport, *, apply: bool) -> None:
    tag = "red" if apply else "cyan"
    for target in report.targets:
        _console.print(
            f"  [{tag}]{target.reason}[/]  {target.path}  "
            f"([dim]{_human(target.size_bytes)}, age {target.age_seconds // 86_400}d[/])"
        )


@app.command("gc")
def ingest_gc(
    apply: bool = typer.Option(
        False, "--apply", help="Actually delete the files (default: dry-run)."
    ),
    retention_days: int = typer.Option(
        14, "--retention-days", min=1,
        help=(
            "Delete published media older than this many days (minimum 1). "
            "0 is rejected: it would match and delete ALL published media."
        ),
    ),
) -> None:
    """Reclaim orphan staged uploads and stale published media under the ingest dir."""
    settings = Settings()
    if settings.ingest_dir is None:
        _console.print(
            "[yellow]No ingest directory configured (TUBEKIT_INGEST_DIR unset); "
            "nothing to do.[/]"
        )
        raise typer.Exit(code=0)

    engine: Engine = make_engine(settings.state_db_path)
    report = collect_gc_targets(
        settings.ingest_dir,
        now_unix=clock.now_unix(),
        token_states=ledger.token_states(engine),
        published_retention_seconds=retention_days * 86_400,
    )

    if not report.targets:
        _console.print("[green]Nothing to reclaim.[/]")
        raise typer.Exit(code=0)

    _print_plan(report, apply=apply)
    summary = f"{len(report.targets)} file(s), {_human(report.total_bytes)}"
    if apply:
        removed = apply_gc(report)
        _console.print(f"\n[green]Removed {len(removed)} file(s)[/] ({summary} planned).")
    else:
        _console.print(
            f"\n[bold]Would reclaim {summary}.[/] "
            "[dim]Dry-run — re-run with --apply to delete.[/]"
        )
    raise typer.Exit(code=0)
