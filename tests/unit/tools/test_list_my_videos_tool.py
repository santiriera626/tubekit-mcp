"""list_my_videos: the tool wrapper dispatches to the listing service, unchanged.

Written before moving the `page_size` bound out of this wrapper and down into
the service, to pin what the move must NOT disturb: the arguments the tool
forwards and its default page size.

The bound itself is asserted in `tests/unit/services/test_listing_service.py`,
against the real service — these tests substitute a fake for it, so they could
not see the check at all once it moved. That is the point of moving it: a
precondition enforced above the service leaves the service accepting anything a
non-MCP caller passes it.
"""

from __future__ import annotations

from typing import Any

import pytest

from tubekit.config import Settings
from tubekit.models.envelope import ToolResultSuccess
from tubekit.server import build_app


class _FakeListingService:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run_list_my_videos(self, **kwargs: Any) -> ToolResultSuccess:
        self.calls.append(kwargs)
        return ToolResultSuccess(data={"items": [], "next_page_token": None})


def _build(channels_path: str) -> Any:
    return build_app(
        Settings(), actor_type="stdio", actor_id="local", channels_path=channels_path
    )


def _envelope(result: Any) -> dict[str, Any]:
    # `res.data` is None for these calls; the envelope travels in structured_content.
    return dict(result.structured_content["result"])


@pytest.mark.asyncio
@pytest.mark.parametrize("good", [1, 50])
async def test_the_bounds_themselves_are_accepted(channels_path: str, good: int) -> None:
    """Inclusive on both ends: 1 and 50 are valid, so an off-by-one would show here."""
    built = _build(channels_path)
    fake = _FakeListingService()
    built.ctx.deps.listing = fake  # type: ignore[assignment]

    await built.mcp.call_tool("list_my_videos", {"channel": "alpha", "page_size": good})

    assert [c["page_size"] for c in fake.calls] == [good]


@pytest.mark.asyncio
async def test_the_default_page_size_reaches_the_service(channels_path: str) -> None:
    built = _build(channels_path)
    fake = _FakeListingService()
    built.ctx.deps.listing = fake  # type: ignore[assignment]

    await built.mcp.call_tool("list_my_videos", {"channel": "alpha"})

    assert fake.calls[0]["page_size"] == 50
    assert fake.calls[0]["page_token"] is None
