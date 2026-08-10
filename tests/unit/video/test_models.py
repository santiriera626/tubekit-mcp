from __future__ import annotations

import pytest

from tubekit.models.video import VideoMetadata, VideoMetadataPatch


def test_video_metadata_minimum_fields() -> None:
    meta = VideoMetadata(
        title="A quiet instrumental mix",
        description="Background instrumental track.",
        tags=["music", "instrumental"],
        ai_disclosure=True,
        made_for_kids=False,
        category_id="10",
    )
    assert meta.title == "A quiet instrumental mix"
    assert meta.tags == ["music", "instrumental"]
    assert meta.ai_disclosure is True


def test_video_metadata_patch_all_optional() -> None:
    patch = VideoMetadataPatch(title="new title")
    assert patch.title == "new title"
    assert patch.description is None


def test_video_metadata_patch_no_fields_is_invalid() -> None:
    with pytest.raises(Exception):
        VideoMetadataPatch()  # type: ignore[call-arg]


def test_video_metadata_publication_defaults_are_optional() -> None:
    meta = VideoMetadata(
        title="A quiet instrumental mix",
        description="Background instrumental track.",
        tags=["alpha"],
        ai_disclosure=False,
        made_for_kids=False,
        category_id="10",
        default_language="es",
        default_audio_language="es",
        embeddable=True,
        license="youtube",
    )
    assert meta.default_audio_language == "es"
    assert meta.embeddable is True
    assert meta.license == "youtube"


def test_video_metadata_patch_accepts_a_publication_default_alone() -> None:
    # A patch touching only a publication default must satisfy the
    # at-least-one-field validator.
    patch = VideoMetadataPatch(embeddable=False)
    assert patch.embeddable is False
    assert VideoMetadataPatch(license="creativeCommon").license == "creativeCommon"
    assert VideoMetadataPatch(default_audio_language="es").default_audio_language == "es"
