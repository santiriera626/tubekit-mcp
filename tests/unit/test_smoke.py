from __future__ import annotations

import re
import tomllib
from pathlib import Path

import tubekit

_SEMVER = re.compile(r"^\d+\.\d+\.\d+(?:[-+].+)?$")


def test_version_is_semver() -> None:
    assert _SEMVER.match(tubekit.__version__), tubekit.__version__


def test_version_matches_pyproject() -> None:
    """The two version anchors must never drift apart.

    `pyproject.toml` decides what version gets built and installed;
    `__version__` decides what `--version` and the `/healthz` payload report.
    Bumping only one ships a package whose self-reported version is a lie —
    which is the failure worth a test, unlike pinning the literal here, which
    only adds a file to edit on every release.
    """
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert tubekit.__version__ == declared
