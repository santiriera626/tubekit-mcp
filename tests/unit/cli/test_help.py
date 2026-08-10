from __future__ import annotations

import os
import subprocess
import sys

from typer.testing import CliRunner

from tubekit.cli.__main__ import app

runner = CliRunner()

# Stable, uncolored, wide help so assertions on option literals (e.g.
# "--channels-dir") never split across lines or carry ANSI escapes.
_HELP_ENV = {"NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "200"}


def _help(*args: str):  # type: ignore[no-untyped-def]
    return runner.invoke(app, [*args, "--help"], env=_HELP_ENV)


def test_root_help_lists_all_subcommands() -> None:
    # `tubekit --help` must exit 0, proving every aliased sub-app import in
    # __main__.py (audit/compliance/quota/auth/channels) resolves.
    result = _help()
    assert result.exit_code == 0
    for sub in ("auth", "audit", "compliance", "quota", "channels"):
        assert sub in result.stdout


def test_auth_help_lists_all_commands() -> None:
    result = _help("auth")
    assert result.exit_code == 0
    for cmd in (
        "init-master-key",
        "rotate-master-key",
        "setup-channel",
        "issue",
        "list",
        "show",
        "revoke",
        "rotate",
    ):
        assert cmd in result.stdout


def test_auth_subcommands_are_real_not_stubs() -> None:
    result = _help("auth", "init-master-key")
    assert result.exit_code == 0
    assert "not yet implemented" not in result.stdout.lower()


def test_channels_subcommands_are_real_not_stubs() -> None:
    result = _help("channels", "list")
    assert result.exit_code == 0
    assert "not yet implemented" not in result.stdout.lower()
    assert "--channels-dir" in result.stdout


def test_audit_compliance_quota_are_real_not_stubs() -> None:
    # The real Plan 02/03 sub-apps must be mounted — never empty inline typers.
    for sub in ("audit", "compliance", "quota"):
        result = _help(sub)
        assert result.exit_code == 0, sub
        assert "not yet implemented" not in result.stdout.lower(), sub
        # An empty stub typer lists no commands; the real apps list at least one.
        assert "Commands" in result.stdout, sub


def test_packaged_cli_entrypoint_smoke() -> None:
    # One subprocess smoke keeps the packaged `python -m tubekit.cli` hook honest:
    # in-process CliRunner cannot catch a broken __main__ module entry. The rest
    # of the help assertions run in-process (above) for speed.
    env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "CLICOLOR_FORCE")}
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    result = subprocess.run(
        [sys.executable, "-m", "tubekit.cli", "--help"],
        capture_output=True, text=True, check=False, env=env,
    )
    assert result.returncode == 0
    for sub in ("auth", "audit", "compliance", "quota", "channels"):
        assert sub in result.stdout
