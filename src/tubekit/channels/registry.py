"""Alias → ChannelConfig registry (ADR D1).

``ChannelRegistry.load(path)`` accepts either a single ``*.toml`` file or a directory
of them (the ADR ``channels/`` layout). Each TOML file holds one table per channel,
keyed by the alias::

    [alpha]
    channel_id = "UCalpha0000000"
    gcp_project_id = "demo-project-prod"
    quota_per_day = 10000
    oauth_scopes = ["https://www.googleapis.com/auth/youtube.upload"]

The TOML table name is the alias; it populates ``ChannelConfig.alias``. Unknown-alias
resolution returns the closest known aliases by Levenshtein distance ≤ 2 (ADR D1).
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from tubekit.channels.errors import UnknownChannel
from tubekit.models.cfg import ChannelConfig

_MAX_SUGGESTION_DISTANCE = 2


def _levenshtein(a: str, b: str) -> int:
    """Iterative Levenshtein edit distance (O(len(a)*len(b)) time, O(len(b)) space)."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    previous = list(range(len(b) + 1))
    for i, ca in enumerate(a, start=1):
        current = [i]
        for j, cb in enumerate(b, start=1):
            cost = 0 if ca == cb else 1
            current.append(
                min(
                    previous[j] + 1,        # deletion
                    current[j - 1] + 1,     # insertion
                    previous[j - 1] + cost, # substitution
                )
            )
        previous = current
    return previous[-1]


class ChannelRegistry:
    """Immutable, in-memory map of alias → ``ChannelConfig`` (ADR D1)."""

    def __init__(self, channels: dict[str, ChannelConfig]) -> None:
        self._channels = dict(channels)

    @classmethod
    def load(cls, path: str | Path) -> ChannelRegistry:
        """Load the registry from a TOML file or a directory of ``*.toml`` files."""
        p = Path(path)
        files = sorted(p.glob("*.toml")) if p.is_dir() else [p]
        channels: dict[str, ChannelConfig] = {}
        for file in files:
            raw: dict[str, Any] = tomllib.loads(file.read_text(encoding="utf-8"))
            for alias, body in raw.items():
                if not isinstance(body, dict):
                    continue  # skip non-table top-level keys
                channels[alias] = ChannelConfig(alias=alias, **body)
        return cls(channels)

    def resolve(self, alias: str) -> ChannelConfig:
        """Return the ``ChannelConfig`` for ``alias`` or raise ``UnknownChannel``."""
        cfg = self._channels.get(alias)
        if cfg is not None:
            return cfg
        suggestions = sorted(
            known
            for known in self._channels
            if _levenshtein(alias, known) <= _MAX_SUGGESTION_DISTANCE
        )
        raise UnknownChannel(alias, suggestions=suggestions)

    def aliases(self) -> list[str]:
        """Return the known aliases, sorted."""
        return sorted(self._channels)
