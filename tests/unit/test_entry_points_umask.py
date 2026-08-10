"""Every entry point must narrow the file-creation mask before it opens state.

Covered here rather than in each transport's own test module because the point
is the *set* — a new entry point that forgets this ships 0644 `state.db` files
again, and the failure is invisible until someone lists the data directory.
"""

from __future__ import annotations

from typing import Any

import pytest
from typer.testing import CliRunner

from tubekit.cli.__main__ import app as cli_app
from tubekit.transport import http_main, stdio_main


class _Spy:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> int:
        self.calls += 1
        return 0o022


def test_http_entry_point_hardens_the_mask(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy()
    monkeypatch.setattr(http_main, "harden_file_creation_mask", spy)
    monkeypatch.setattr(http_main, "build_app", lambda *a, **k: pytest.fail("must not build"))

    # --version returns before building anything; the mask is still narrowed
    # first, so a run that only prints the version leaves no wider default
    # behind for anything else sharing the process.
    assert http_main.main(["--version"]) == 0
    assert spy.calls == 1


def test_stdio_entry_point_hardens_the_mask(monkeypatch: pytest.MonkeyPatch) -> None:
    spy = _Spy()
    monkeypatch.setattr(stdio_main, "harden_file_creation_mask", spy)

    assert stdio_main.main(["--version"]) == 0
    assert spy.calls == 1


def test_cli_entry_point_hardens_the_mask(monkeypatch: pytest.MonkeyPatch) -> None:
    """`tubekit audit export`/`seal` write chain segments — same exposure."""
    import tubekit.cli.__main__ as cli_root

    spy = _Spy()
    monkeypatch.setattr(cli_root, "harden_file_creation_mask", spy)

    result = CliRunner().invoke(cli_app, ["audit", "--help"])
    assert result.exit_code == 0, result.output
    assert spy.calls == 1


def test_cli_help_still_works() -> None:
    """The root callback must not break `no_args_is_help` or --help."""
    result: Any = CliRunner().invoke(cli_app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "audit" in result.output
