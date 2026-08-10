"""Video metadata models."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

PrivacyStatus = Literal["private", "unlisted", "public"]
License = Literal["youtube", "creativeCommon"]


class VideoMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str
    description: str
    tags: list[str] = Field(default_factory=list)
    ai_disclosure: bool
    made_for_kids: bool | None  # explicit None means "unset"; rule KIDS_FLAG_NOT_SET catches it
    category_id: str
    # Publication defaults. None means "not our call": the field is omitted from
    # the API body so the YouTube/channel default applies.
    default_language: str | None = None
    default_audio_language: str | None = None
    embeddable: bool | None = None
    license: License | None = None


class VideoMetadataPatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    title: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    ai_disclosure: bool | None = None
    made_for_kids: bool | None = None
    category_id: str | None = None
    privacy_status: PrivacyStatus | None = None
    default_language: str | None = None
    default_audio_language: str | None = None
    embeddable: bool | None = None
    license: License | None = None

    @model_validator(mode="after")
    def _at_least_one_field(self) -> VideoMetadataPatch:
        if all(getattr(self, f) is None for f in type(self).model_fields):
            raise ValueError("VideoMetadataPatch must set at least one field")
        return self

