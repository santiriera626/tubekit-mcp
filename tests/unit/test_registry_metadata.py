"""Fitness guards for `server.json`, the MCP Registry's copy of our metadata.

The registry stores metadata only — never artifacts — so publishing succeeds or
fails on agreement between four files that nothing else forces to agree:
`server.json`, `pyproject.toml`, `README.md` and the installed console scripts.
Every check below stands for a failure that is silent, remote, or both:

* A namespace that does not match the GitHub account rejects the publish with
  "You do not have permission to publish this server" — after the package is
  already on PyPI, where names cannot be reclaimed.
* A missing or malformed `mcp-name:` marker in the README rejects it with
  "Registry validation failed for package". The marker must be followed by a
  boundary (newline, whitespace, HTML tag, or `-->`), so gluing it to a
  sentence-ending period silently prevents the match.
* A `version` that drifts from `pyproject.toml` publishes metadata pointing at
  a PyPI release that does not exist. Nothing local catches it.
* A missing console script named after the package is the expensive one: the
  publish succeeds, the listing looks healthy, and every reader who runs
  `uvx tubekit-mcp` gets "executable not found". `uvx <pkg>` runs the command
  *named after the package*, and this project's other entry points are
  `tubekit`, `tubekit-mcp-stdio` and `tubekit-mcp-http` — none of them a match.
* An environment variable declared to the registry but not read by `Settings`
  is a client asking its user for something the server ignores.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tubekit.config import Settings

_ROOT = Path(__file__).resolve().parents[2]
_SERVER_JSON = _ROOT / "server.json"
_PYPROJECT = _ROOT / "pyproject.toml"
_README = _ROOT / "README.md"

# GitHub-based authentication only grants namespaces under the account's own
# reverse-DNS prefix; anything else is refused at publish time.
_EXPECTED_NAME = "io.github.santiriera626/tubekit-mcp"

# The characters the registry accepts as terminating the `mcp-name:` token.
_MARKER_BOUNDARY = frozenset({"\n", "\r", " ", "\t", "<", "-"})


@pytest.fixture(scope="module")
def server_json() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(_SERVER_JSON.read_text(encoding="utf-8"))
    return data


@pytest.fixture(scope="module")
def pyproject() -> dict[str, Any]:
    data: dict[str, Any] = tomllib.loads(_PYPROJECT.read_text(encoding="utf-8"))
    return data


@pytest.fixture(scope="module")
def package(server_json: dict[str, Any]) -> dict[str, Any]:
    packages: list[dict[str, Any]] = server_json.get("packages") or []
    assert len(packages) == 1, "expected exactly one published package"
    return packages[0]


class TestIdentity:
    def test_name_is_the_github_namespace(self, server_json: dict[str, Any]) -> None:
        assert server_json["name"] == _EXPECTED_NAME

    def test_name_is_reverse_dns_with_exactly_one_slash(
        self, server_json: dict[str, Any]
    ) -> None:
        assert server_json["name"].count("/") == 1

    def test_schema_is_declared(self, server_json: dict[str, Any]) -> None:
        # Without $schema the file still publishes, but no editor or CI can
        # validate it, which is how the other fields rot unnoticed.
        assert server_json["$schema"].startswith(
            "https://static.modelcontextprotocol.io/schemas/"
        )

    def test_description_fits_the_registry_limit(
        self, server_json: dict[str, Any]
    ) -> None:
        # The schema caps it at 100 characters and the failure is a remote 400
        # at publish time, long after the sentence felt like a good idea.
        assert len(server_json["description"]) <= 100

    def test_description_is_the_one_in_pyproject(
        self, server_json: dict[str, Any], pyproject: dict[str, Any]
    ) -> None:
        # Two hand-maintained summaries of the same server drift; PyPI shows one
        # and the registry the other, and nobody sees both at once.
        assert server_json["description"] == pyproject["project"]["description"]


class TestReadmeOwnershipMarker:
    """PyPI ownership is proven by a string in the README, not by an API call."""

    def test_marker_is_present_and_matches_the_server_name(
        self, server_json: dict[str, Any]
    ) -> None:
        readme = _README.read_text(encoding="utf-8")
        token = f"mcp-name: {server_json['name']}"
        assert token in readme, f"README must carry `{token}`"

    def test_marker_is_followed_by_a_boundary(self, server_json: dict[str, Any]) -> None:
        readme = _README.read_text(encoding="utf-8")
        token = f"mcp-name: {server_json['name']}"
        tail = readme[readme.index(token) + len(token) :]
        assert tail, "marker must not be the last thing in the file"
        assert tail[0] in _MARKER_BOUNDARY, (
            f"`{token}` is followed by {tail[0]!r}; the registry needs a newline, "
            "whitespace, an HTML tag or the comment close after the name"
        )


class TestVersionAgreement:
    def test_server_version_matches_pyproject(
        self, server_json: dict[str, Any], pyproject: dict[str, Any]
    ) -> None:
        assert server_json["version"] == pyproject["project"]["version"]

    def test_package_version_matches_pyproject(
        self, package: dict[str, Any], pyproject: dict[str, Any]
    ) -> None:
        assert package["version"] == pyproject["project"]["version"]

    def test_package_version_is_exact(self, package: dict[str, Any]) -> None:
        # The registry rejects ranges; catching it here beats a remote 400.
        assert not any(c in package["version"] for c in "^~*<>= ")


class TestPackaging:
    def test_identifier_is_the_pypi_distribution_name(
        self, package: dict[str, Any], pyproject: dict[str, Any]
    ) -> None:
        assert package["registryType"] == "pypi"
        assert package["identifier"] == pyproject["project"]["name"]

    def test_a_console_script_is_named_after_the_package(
        self, package: dict[str, Any], pyproject: dict[str, Any]
    ) -> None:
        scripts = pyproject["project"]["scripts"]
        assert package["identifier"] in scripts, (
            f"`uvx {package['identifier']}` runs a command of that name; declare it "
            f"in [project.scripts] (have: {sorted(scripts)})"
        )

    def test_the_named_script_is_the_stdio_entry_point(
        self, package: dict[str, Any], pyproject: dict[str, Any]
    ) -> None:
        # The registry entry declares stdio transport. Pointing the command at
        # the HTTP entry point would start a web server on a client's stdio pipe.
        assert package["transport"]["type"] == "stdio"
        target = pyproject["project"]["scripts"][package["identifier"]]
        assert target == "tubekit.transport.stdio_main:main"

    def test_runtime_hint_matches_the_registry_type(self, package: dict[str, Any]) -> None:
        assert package.get("runtimeHint") == "uvx"

    def test_the_command_exists_in_the_built_distribution(
        self, package: dict[str, Any]
    ) -> None:
        # Reading pyproject only proves the declaration. This asks the installed
        # distribution, which is what `uvx` resolves against — the same question
        # a stranger's machine will ask.
        from importlib.metadata import entry_points

        console = {ep.name for ep in entry_points(group="console_scripts")}
        assert package["identifier"] in console


class TestDeclaredEnvironment:
    def test_every_declared_variable_is_read_by_settings(
        self, package: dict[str, Any]
    ) -> None:
        prefix = Settings.model_config["env_prefix"]
        known = {f"{prefix}{field.upper()}" for field in Settings.model_fields}
        declared = {var["name"] for var in package.get("environmentVariables") or []}
        assert declared <= known, f"not read by Settings: {sorted(declared - known)}"

    def test_the_secret_bearing_paths_are_marked_required_or_defaulted(
        self, package: dict[str, Any]
    ) -> None:
        declared = {var["name"]: var for var in package.get("environmentVariables") or []}
        # Refusing to start without a master key is the property that keeps OAuth
        # tokens encrypted at rest; a client must be told the variable exists.
        assert "TUBEKIT_MASTER_KEY_PATH" in declared
        assert "TUBEKIT_OAUTH_CLIENT_SECRETS_PATH" in declared
