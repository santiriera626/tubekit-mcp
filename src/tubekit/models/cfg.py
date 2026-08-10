"""Channel registry and API-token scope models (ADR D1, D7)."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class ChannelConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    alias: str
    channel_id: str
    gcp_project_id: str
    quota_per_day: int = Field(default=10000, ge=1)
    oauth_scopes: list[str] = Field(default_factory=list)

    @field_validator("alias")
    @classmethod
    def _alias_charset(cls, v: str) -> str:
        if not _ALIAS_RE.match(v):
            raise ValueError(
                "channel alias must match ^[a-z0-9][a-z0-9_-]{0,31}$"
            )
        return v

    @field_validator("channel_id")
    @classmethod
    def _channel_id_prefix(cls, v: str) -> str:
        if not v.startswith("UC") or len(v) < 10:
            raise ValueError("channel_id must start with 'UC' and look like a real YouTube ID")
        return v


class TokenScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed_channels: list[str] = Field(default_factory=lambda: ["*"])
    allowed_tools: list[str] = Field(default_factory=lambda: ["*"])

    def allows(self, *, channel: str, tool: str) -> bool:
        return self._matches(self.allowed_channels, channel) and self._matches(
            self.allowed_tools, tool
        )

    @staticmethod
    def _matches(allow_list: list[str], value: str) -> bool:
        return "*" in allow_list or value in allow_list
