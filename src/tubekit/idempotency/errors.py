"""Idempotency exception taxonomy (ADR D6; Plan 00 Seam 7).

``IdempotencyConflict`` is raised internally by ``idempotency.ledger.lookup`` and
re-exported from ``ledger.py``. Keyword-field constructor; ``.payload`` carries
the exact ADR D6 keys. Service-tier: no FastMCP imports.
"""

from __future__ import annotations

from typing import Any


class IdempotencyConflict(Exception):
    """Same key reused with a different ``video_sha256`` (ADR D6)."""

    def __init__(
        self,
        *,
        channel_alias: str,
        idempotency_key: str,
        stored_video_sha256: str,
        submitted_video_sha256: str,
        stored_created_at_unix: int,
    ) -> None:
        self.channel_alias = channel_alias
        self.idempotency_key = idempotency_key
        self.stored_video_sha256 = stored_video_sha256
        self.submitted_video_sha256 = submitted_video_sha256
        self.stored_created_at_unix = stored_created_at_unix
        super().__init__(
            f"idempotency_key {idempotency_key!r} reused with a different video"
        )

    @property
    def payload(self) -> dict[str, Any]:
        """The exact ADR D6 conflict payload (keys verbatim)."""
        return {
            "channel_alias": self.channel_alias,
            "idempotency_key": self.idempotency_key,
            "stored_video_sha256": self.stored_video_sha256,
            "submitted_video_sha256": self.submitted_video_sha256,
            "stored_created_at_unix": self.stored_created_at_unix,
        }
