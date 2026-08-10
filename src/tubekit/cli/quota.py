"""`tubekit quota status` (ADR D5).

Colored per-physical-bucket usage bars with per-channel attribution beneath.
Reads ``quota_buckets`` for the current state and ``quota_ledger`` for the
per-channel attribution of charged (positive) units.
"""

from __future__ import annotations

import typer
from rich.console import Console
from sqlalchemy import text

from tubekit.config import Settings
from tubekit.db import make_engine

app = typer.Typer(no_args_is_help=True, help="YouTube quota status")
# Fixed width so long bucket keys / bars are never clipped without a TTY.
_console = Console(width=200)

_BAR_WIDTH = 30


def _bar(used: int, total: int) -> str:
    ratio = 0.0 if total <= 0 else min(1.0, used / total)
    filled = int(ratio * _BAR_WIDTH)
    if ratio >= 0.9:
        color = "red"
    elif ratio >= 0.7:
        color = "yellow"
    else:
        color = "green"
    bar = "█" * filled + "░" * (_BAR_WIDTH - filled)
    return f"[{color}]{bar}[/] {used}/{total} ({ratio * 100:.0f}%)"


@app.command("status")
def quota_status() -> None:
    """Show colored usage bars per physical bucket with per-channel attribution."""
    settings = Settings()
    engine = make_engine(settings.state_db_path)

    with engine.connect() as conn:
        buckets = conn.execute(
            text(
                "SELECT bucket_key, quota_per_day, units_used, last_reset_at_la_date "
                "FROM quota_buckets ORDER BY bucket_key"
            )
        ).all()
        if not buckets:
            _console.print("[dim]No quota buckets yet.[/]")
            raise typer.Exit(code=0)

        for b in buckets:
            _console.print(
                f"\n[bold]{b.bucket_key}[/]  (reset LA {b.last_reset_at_la_date})"
            )
            _console.print(f"  {_bar(int(b.units_used), int(b.quota_per_day))}")
            attribution = conn.execute(
                text(
                    "SELECT channel_alias, SUM(units) AS used "
                    "FROM quota_ledger WHERE bucket_key = :k AND units > 0 "
                    "GROUP BY channel_alias ORDER BY used DESC"
                ),
                {"k": b.bucket_key},
            ).all()
            for row in attribution:
                _console.print(f"    [cyan]{row.channel_alias}[/]: {int(row.used)} units")

    raise typer.Exit(code=0)
