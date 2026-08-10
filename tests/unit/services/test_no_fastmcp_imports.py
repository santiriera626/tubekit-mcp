"""ADR D10 guard: the pure core must never import the protocol framework.

Audit finding #19 (2026-06-15): the original guard checked only services/upstream/
oauth, non-recursively, by substring — so it missed 8+ pure packages and top-level
modules, aliased imports (`import fastmcp as fm`), nested imports
(`from mcp.types import X`), and raised false positives on look-alikes
(`import mcpx` contains the substring `import mcp`).

This version is AST-based and sweeps the ENTIRE pure-core surface (rglob), exempting
only the protocol edge: the composition root, the `@mcp.tool` wrappers, and the
transport entry points.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[3] / "src" / "tubekit"

# Root packages that ARE the protocol framework. A module is a violation iff it
# imports one of these (exactly, or as a dotted prefix).
_PROTOCOL_ROOTS = frozenset({"fastmcp", "mcp"})

# The protocol edge — the ONLY modules permitted to import fastmcp/mcp (ADR D10):
# the composition root, the transport entry points, and everything under tools/.
_ALLOWED_EDGE = frozenset({"server.py", "transport/http_main.py", "transport/stdio_main.py"})
_ALLOWED_EDGE_PREFIXES = ("tools/",)


def _protocol_import(source: str) -> str | None:
    """Return the first fastmcp/mcp module `source` imports, or None (AST-based).

    Catches ``import mcp``, ``import fastmcp as fm``, ``from mcp.types import X``,
    ``from fastmcp import Y`` — while ignoring look-alikes (``import mcpx``,
    ``from mcplib ...``), string literals, comments, and identifiers named ``mcp``.
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".", 1)[0] in _PROTOCOL_ROOTS:
                    return alias.name
        elif (
            isinstance(node, ast.ImportFrom)
            and node.level == 0  # absolute import; relative imports are local by nature
            and node.module is not None
            and node.module.split(".", 1)[0] in _PROTOCOL_ROOTS
        ):
            return node.module
    return None


def _is_edge(rel_posix: str) -> bool:
    return rel_posix in _ALLOWED_EDGE or rel_posix.startswith(_ALLOWED_EDGE_PREFIXES)


def _pure_modules() -> list[Path]:
    out: list[Path] = []
    for py in SRC.rglob("*.py"):
        rel = py.relative_to(SRC).as_posix()
        if "__pycache__" in rel or _is_edge(rel):
            continue
        out.append(py)
    return out


# --- detector contract (these are what a substring check got wrong) ---


@pytest.mark.parametrize(
    "source",
    [
        "import fastmcp",
        "import fastmcp as fm",
        "from fastmcp import FastMCP",
        "import mcp",
        "import mcp.types",
        "from mcp.types import Tool",
        "from mcp import types",
    ],
)
def test_detector_flags_protocol_imports(source: str) -> None:
    assert _protocol_import(source) is not None


@pytest.mark.parametrize(
    "source",
    [
        "import mcpx",  # look-alike — substring matching's false positive
        "from mcplib import thing",
        "import fastmcpx",
        'x = "import fastmcp"',  # string literal, not an import
        "# import fastmcp",  # comment
        "mcp = 1",  # identifier named mcp
        "def mcp():\n    return 1",
        "from . import sibling",  # relative import
        "from tubekit.services import deps",
    ],
)
def test_detector_ignores_lookalikes_and_local_imports(source: str) -> None:
    assert _protocol_import(source) is None


# --- full-surface D10 sweep ---


def test_pure_core_never_imports_the_protocol_framework() -> None:
    offenders = []
    for py in _pure_modules():
        found = _protocol_import(py.read_text(encoding="utf-8"))
        if found is not None:
            offenders.append(f"{py.relative_to(SRC).as_posix()} imports `{found}`")
    assert not offenders, "pure-core must not import fastmcp/mcp (ADR D10):\n" + "\n".join(
        offenders
    )


def test_allowed_edge_is_real() -> None:
    # If an edge file is renamed/moved, fail loudly here rather than silently
    # exempting nothing (or letting a new pure violation slip through).
    for rel in _ALLOWED_EDGE:
        assert (SRC / rel).is_file(), f"exempted edge file missing: {rel} (update _ALLOWED_EDGE)"
    assert (SRC / "tools").is_dir()


def test_sweep_covers_the_pure_surface() -> None:
    # Guard against a globbing bug that would make the sweep pass vacuously.
    mods = {p.relative_to(SRC).as_posix() for p in _pure_modules()}
    assert any(m.startswith("services/") for m in mods)
    assert any(m.startswith("upstream/") for m in mods)
    assert any(m.startswith("oauth/") for m in mods)
    assert any(m.startswith("transport/") for m in mods)  # ingest_endpoint, auth_middleware
    assert {"config.py", "db.py", "api_tokens.py"} <= mods
    assert len(mods) >= 30
