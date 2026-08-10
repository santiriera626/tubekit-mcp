"""`tubekit compliance` commands (ADR D4).

Thin CLI shell over the compliance engine — no business logic lives here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from tubekit.compliance import builtin  # noqa: F401  (populate registry)
from tubekit.compliance.manifest import export_manifest
from tubekit.compliance.registry import all_rules, evaluate
from tubekit.models.compliance import Severity
from tubekit.models.video import VideoMetadata

app = typer.Typer(no_args_is_help=True, help="Compliance rules catalog")
# A generous fixed width so rule ids/descriptions are never truncated when there
# is no TTY (e.g. under CliRunner / piped output), which would otherwise clip the
# table columns to 80 cols.
_console = Console(width=200)

_SEVERITY_STYLE = {
    Severity.ERROR: "bold red",
    Severity.WARNING: "yellow",
    Severity.INFO: "cyan",
}


@app.command("list")
def compliance_list() -> None:
    """List every registered rule (id, severity, field, description)."""
    table = Table(title="Compliance rules")
    table.add_column("id", style="bold")
    table.add_column("severity")
    table.add_column("field")
    table.add_column("description")
    for spec in all_rules():
        table.add_row(
            spec.id,
            f"[{_SEVERITY_STYLE[spec.severity]}]{spec.severity}[/]",
            spec.field,
            spec.description,
        )
    _console.print(table)


@app.command("manifest")
def compliance_manifest(
    fmt: Annotated[str, typer.Option("--format", help="yaml or json")] = "yaml",
) -> None:
    """Export the rule catalog as YAML or JSON for external auditors."""
    if fmt not in ("yaml", "json"):
        typer.echo(f"unsupported format {fmt!r}; expected 'yaml' or 'json'", err=True)
        raise typer.Exit(code=2)
    typer.echo(export_manifest(fmt=fmt))  # type: ignore[arg-type]


@app.command("test")
def compliance_test(
    fixture: Annotated[Path, typer.Argument(exists=True, readable=True)],
    thumbnail_present: Annotated[bool, typer.Option("--thumbnail/--no-thumbnail")] = True,
) -> None:
    """Run the report against a saved fixture; exit 0 if passed, 1 otherwise."""
    raw = json.loads(fixture.read_text(encoding="utf-8"))
    meta = VideoMetadata.model_validate(raw)
    report = evaluate(meta, thumbnail_present=thumbnail_present)

    verdict = "[bold green]PASSED[/]" if report.passed else "[bold red]FAILED[/]"
    _console.print(f"Compliance: {verdict}  ({report.rule_count} rules evaluated)")
    for v in report.violations:
        style = _SEVERITY_STYLE[v.severity]
        _console.print(f"  [{style}]{v.severity.upper()}[/] {v.rule_id}: {v.human_message}")
        if v.suggestion is not None:
            s = v.suggestion
            detail = f"action={s.action} field={s.field}"
            if s.value is not None:
                detail += f" value={s.value!r}"
            if s.pattern is not None:
                detail += f" pattern={s.pattern!r} replacement={s.replacement!r}"
            _console.print(f"      suggestion: {detail}")

    raise typer.Exit(code=0 if report.passed else 1)
