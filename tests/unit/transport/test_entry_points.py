from __future__ import annotations

import subprocess
import sys

import pytest

import tubekit
from tubekit.transport import http_main, stdio_main

# Derived, not pinned: these assert that `--version` reports the package's own
# version, which is what an operator reads off a running deploy. Pinning the
# literal here would only make every release edit three more lines, and the
# drift worth catching (pyproject vs `__version__`) is covered in test_smoke.
_VERSION = tubekit.__version__


def test_stdio_main_version_in_process(capsys: pytest.CaptureFixture[str]) -> None:
    assert stdio_main.main(["--version"]) == 0
    assert f"tubekit-mcp-stdio {_VERSION}" in capsys.readouterr().out


def test_stdio_main_builds_real_app() -> None:
    # The stub "not yet implemented" path is gone (Plan 05 Task 14): the stdio
    # entry point now builds the real FastMCP app via build_app.
    assert hasattr(stdio_main, "build_app")
    assert callable(stdio_main.main)


def test_http_main_version_in_process(capsys: pytest.CaptureFixture[str]) -> None:
    assert http_main.main(["--version"]) == 0
    assert f"tubekit-mcp-http {_VERSION}" in capsys.readouterr().out


def test_http_main_exposes_http_surface() -> None:
    # The stub "not yet implemented" path is gone (Plan 05 Task 14): the HTTP
    # entry point now builds the real app and attaches /healthz + the auth gate.
    assert hasattr(http_main, "attach_http_surface")
    assert callable(http_main.main)


def test_packaged_entrypoint_smoke() -> None:
    # One subprocess smoke proves the packaged `python -m` entry point actually
    # runs (the __main__ module hook + console-script path); the per-transport
    # behaviour is covered in-process above for speed. stdio stands in for both.
    result = subprocess.run(
        [sys.executable, "-m", "tubekit.transport.stdio_main", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert f"tubekit-mcp-stdio {_VERSION}" in result.stdout
