"""`tubekit audit` CLI commands (ADR D3).

Thin Typer adapter over ``tubekit.audit``: builds the engine from Settings, calls the
package, formats output, and owns the process exit code (non-zero on verify mismatch).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy.engine import Engine

from tubekit.audit.seal import SealIntegrityError, export_window, seal_segment
from tubekit.audit.segments import SEGMENT_GLOB, verify_segments
from tubekit.audit.verify import verify_chain
from tubekit.config import Settings
from tubekit.db import make_engine

app = typer.Typer(no_args_is_help=True, help="Audit log verification and export (ADR D3)")

_NANOS_PER_SECOND = 1_000_000_000


def _engine() -> Engine:
    return make_engine(Settings().state_db_path)


def _date_to_unix_nanos(value: str, *, end_of_day: bool) -> int:
    """Convert a ``YYYY-MM-DD`` date to unix nanoseconds (UTC).

    ``end_of_day`` extends to 23:59:59.999999999 so ``--to`` is inclusive.
    """
    day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    seconds = int(day.timestamp())
    if end_of_day:
        return (seconds + 86_400) * _NANOS_PER_SECOND - 1
    return seconds * _NANOS_PER_SECOND


@app.command("verify")
def verify(
    from_seq: Annotated[int | None, typer.Option("--from-seq")] = None,
    to_seq: Annotated[int | None, typer.Option("--to-seq")] = None,
    trust_seals: Annotated[bool, typer.Option("--trust-seals")] = False,
) -> None:
    """Recompute the chain and exit non-zero on any divergence (ADR D3)."""
    engine = _engine()
    try:
        result = verify_chain(
            engine, from_seq=from_seq, to_seq=to_seq, trust_seals=trust_seals
        )
    finally:
        engine.dispose()

    if result.ok:
        typer.echo(f"OK: chain verified, {result.rows_checked} row(s) checked.")
        raise typer.Exit(code=0)
    typer.echo(
        f"FAIL: chain diverges at seq {result.first_divergent_seq} "
        f"(checked {result.rows_checked} row(s) before divergence)."
    )
    raise typer.Exit(code=1)


@app.command("export")
def export(
    from_date: Annotated[str, typer.Option("--from", help="YYYY-MM-DD, inclusive")],
    to_date: Annotated[str, typer.Option("--to", help="YYYY-MM-DD, inclusive")],
    fmt: Annotated[str, typer.Option("--format", help="jsonl|csv")] = "jsonl",
    out: Annotated[
        Path, typer.Option("--out", help="output file path")
    ] = Path("audit_export.jsonl"),
) -> None:
    """Export the audit window ``[--from, --to]`` to JSONL or CSV (ADR D3)."""
    if fmt not in ("jsonl", "csv"):
        typer.echo("error: --format must be 'jsonl' or 'csv'")
        raise typer.Exit(code=2)
    engine = _engine()
    try:
        count = export_window(
            engine,
            from_unix_nanos=_date_to_unix_nanos(from_date, end_of_day=False),
            to_unix_nanos=_date_to_unix_nanos(to_date, end_of_day=True),
            fmt=fmt,  # type: ignore[arg-type]
            out_path=out,
        )
    finally:
        engine.dispose()
    typer.echo(f"exported {count} row(s) to {out}")


@app.command("verify-segments")
def verify_segments_cmd(
    seg_dir: Annotated[
        Path, typer.Option("--dir", help="directory holding audit_seg_*.jsonl.zst")
    ],
) -> None:
    """Check the sealed artifacts in ``--dir`` against the live database (ADR D3 §4).

    Complements ``verify``, which can only ever compare the database with itself:
    it takes each segment's master hash out of the same rows it is auditing. This
    reads the exported artifacts back — sidecar digest, per-row hashes, segment
    master hash — and reports any row the artifact holds that the database has
    lost or altered.

    Point ``--dir`` at a copy kept **off this machine**. An artifact sitting next
    to `state.db` is controlled by whoever controls `state.db`, and then this
    proves nothing.
    """
    engine = _engine()
    try:
        result = verify_segments(engine, seg_dir=seg_dir)
    finally:
        engine.dispose()

    for verdict in result.verdicts:
        status = "OK  " if verdict.ok else "FAIL"
        typer.echo(f"{status} {verdict.path.name} ({verdict.row_count} row(s))")
        for problem in verdict.problems:
            typer.echo(f"       {problem}", err=True)

    if result.segments_checked == 0:
        # Not a pass: "0 segments verified" would read as success, and a missing
        # artifact is exactly what this command exists to surface.
        typer.echo(f"FAIL: no {SEGMENT_GLOB} artifacts found in {seg_dir}", err=True)
        raise typer.Exit(code=1)
    if result.ok:
        typer.echo(f"OK: {result.segments_checked} segment(s) match the database.")
        raise typer.Exit(code=0)
    raise typer.Exit(code=1)


@app.command("seal")
def seal(
    from_seq: Annotated[int, typer.Option("--from-seq")],
    to_seq: Annotated[int, typer.Option("--to-seq")],
    segment_index: Annotated[int, typer.Option("--segment-index")] = 0,
    out_dir: Annotated[
        Path,
        typer.Option(
            "--out-dir",
            help="directory for the sealed artifact; keep it OUT of the state "
            "directory and copy it off the machine",
        ),
    ] = Path("./audit-segments"),
) -> None:
    """Seal rows ``[--from-seq, --to-seq]`` to a compressed segment (ADR D3 section 4)."""
    engine = _engine()
    try:
        result = seal_segment(
            engine,
            segment_index=segment_index,
            from_seq=from_seq,
            to_seq=to_seq,
            out_dir=out_dir,
        )
    except SealIntegrityError as exc:
        # A refusal to seal is an operational answer, not a crash: print it and
        # exit non-zero so a scripted sealing run stops instead of moving on.
        typer.echo(f"refusing to seal: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    finally:
        engine.dispose()
    typer.echo(
        f"sealed segment {result.segment_index}: {result.row_count} row(s) "
        f"-> {result.export_path.name} (segment_master_hash={result.segment_master_hash})"
    )


if __name__ == "__main__":
    app()
