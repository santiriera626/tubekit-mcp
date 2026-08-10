"""Channel registry package (ADR D1; orphan assigned to Plan 02 by Plan 00).

Resolves a human-readable channel alias to an immutable ``ChannelConfig`` loaded
once from a TOML registry. Pure config + persistence-free; imports no FastMCP.
"""

from tubekit.channels.errors import UnknownChannel
from tubekit.channels.registry import ChannelRegistry

__all__ = ["ChannelRegistry", "UnknownChannel"]
