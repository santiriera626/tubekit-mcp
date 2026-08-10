"""e2e gating (ADR §4). The whole suite is skipped unless TUBEKIT_E2E=1."""

from __future__ import annotations

import os

import pytest


@pytest.fixture(scope="session", autouse=True)
def _require_e2e() -> None:
    if os.environ.get("TUBEKIT_E2E") != "1":
        pytest.skip("e2e suite disabled (set TUBEKIT_E2E=1 to enable)", allow_module_level=True)


@pytest.fixture(scope="session")
def e2e_channel() -> str:
    alias = os.environ.get("TUBEKIT_E2E_CHANNEL")
    if not alias:
        pytest.skip("TUBEKIT_E2E_CHANNEL not set")
    return alias


@pytest.fixture(scope="session")
def e2e_video() -> str:
    path = os.environ.get("TUBEKIT_E2E_VIDEO")
    if not path or not os.path.exists(path):
        pytest.skip("TUBEKIT_E2E_VIDEO unset or missing")
    return path
