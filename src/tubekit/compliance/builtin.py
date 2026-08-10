"""The 7 MVP compliance rules + optional THUMBNAIL_MISSING (ADR D4).

Each rule is a pure predicate ``VideoMetadata -> Violation | None`` registered
via ``@rule`` at import time. Where ADR D8's self-correction demo expects the
client to fix the input, the ``Violation`` carries a ``Suggestion``.

THUMBNAIL_MISSING is special: it needs the upload-time ``thumbnail_present``
flag, which is not a field of ``VideoMetadata``. It is registered through a
thin adapter that reads the flag from a contextvar set by ``evaluate``; the
underlying predicate ``check_thumbnail_missing`` is also exposed directly for
unit testing.
"""

from __future__ import annotations

import re
from contextvars import ContextVar, Token

from tubekit.compliance.registry import rule
from tubekit.models.compliance import Action, Severity, Suggestion, Violation
from tubekit.models.video import VideoMetadata

TITLE_MAX_LEN = 100
DESCRIPTION_MAX_LEN = 5000
TAGS_MAX_TOTAL_CHARS = 500

# The 5 documented clickbait regexes (ADR D4 table). Case-insensitive.
CLICKBAIT_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(r"YOU WON'?T BELIEVE", re.IGNORECASE),
    re.compile(r"GONE WRONG", re.IGNORECASE),
    re.compile(r"DOCTORS HATE", re.IGNORECASE),
    re.compile(r"SHOCKED", re.IGNORECASE),
    re.compile(r"FINALLY THE TRUTH", re.IGNORECASE),
)

# Set by evaluate() so the registered THUMBNAIL_MISSING adapter can read the
# upload-time flag without it being a VideoMetadata field.
_thumbnail_present: ContextVar[bool] = ContextVar("_thumbnail_present", default=True)


@rule(id="AI_DISCLOSURE_MISSING", severity=Severity.WARNING, field="metadata.ai_disclosure")
def check_ai_disclosure(meta: VideoMetadata) -> Violation | None:
    """AI disclosure flag is false; confirm the channel owner intends this (advisory).

    Advisory (WARNING) since 2026-07-12: whether to declare AI-generated content
    is a per-channel policy decision that belongs to the channel owner, not a
    hard publishing gate. The rule still surfaces in every report so the choice
    is always conscious, but it must never abort an upload.
    """
    if meta.ai_disclosure:
        return None
    return Violation(
        rule_id="AI_DISCLOSURE_MISSING",
        severity=Severity.WARNING,
        field_path="metadata.ai_disclosure",
        human_message=(
            "AI disclosure flag is false; confirm this is the channel owner's "
            "intended policy for AI-generated content."
        ),
        suggestion=Suggestion(
            action=Action.SET, field="metadata.ai_disclosure", value=True
        ),
    )


@rule(id="TITLE_EMPTY", severity=Severity.ERROR, field="metadata.title")
def check_title_empty(meta: VideoMetadata) -> Violation | None:
    """Title must not be empty or whitespace-only."""
    if meta.title.strip():
        return None
    return Violation(
        rule_id="TITLE_EMPTY",
        severity=Severity.ERROR,
        field_path="metadata.title",
        human_message="Title is empty or whitespace-only.",
        suggestion=Suggestion(action=Action.SET, field="metadata.title", value=""),
    )


@rule(id="TITLE_TOO_LONG", severity=Severity.ERROR, field="metadata.title")
def check_title_too_long(meta: VideoMetadata) -> Violation | None:
    """Title must be at most 100 characters."""
    if len(meta.title) <= TITLE_MAX_LEN:
        return None
    return Violation(
        rule_id="TITLE_TOO_LONG",
        severity=Severity.ERROR,
        field_path="metadata.title",
        human_message=f"Title is {len(meta.title)} characters; the maximum is {TITLE_MAX_LEN}.",
        suggestion=Suggestion(
            action=Action.TRUNCATE, field="metadata.title", value=TITLE_MAX_LEN
        ),
    )


@rule(id="DESCRIPTION_TOO_LONG", severity=Severity.ERROR, field="metadata.description")
def check_description_too_long(meta: VideoMetadata) -> Violation | None:
    """Description must be at most 5000 characters."""
    if len(meta.description) <= DESCRIPTION_MAX_LEN:
        return None
    return Violation(
        rule_id="DESCRIPTION_TOO_LONG",
        severity=Severity.ERROR,
        field_path="metadata.description",
        human_message=(
            f"Description is {len(meta.description)} characters; "
            f"the maximum is {DESCRIPTION_MAX_LEN}."
        ),
        suggestion=Suggestion(
            action=Action.TRUNCATE, field="metadata.description", value=DESCRIPTION_MAX_LEN
        ),
    )


@rule(id="TAGS_TOO_MANY_CHARS", severity=Severity.ERROR, field="metadata.tags")
def check_tags_too_many_chars(meta: VideoMetadata) -> Violation | None:
    """Total characters across all tags must be at most 500."""
    total = sum(len(t) for t in meta.tags)
    if total <= TAGS_MAX_TOTAL_CHARS:
        return None
    return Violation(
        rule_id="TAGS_TOO_MANY_CHARS",
        severity=Severity.ERROR,
        field_path="metadata.tags",
        human_message=(
            f"Tags total {total} characters; the maximum combined length is "
            f"{TAGS_MAX_TOTAL_CHARS}."
        ),
        suggestion=Suggestion(
            action=Action.TRUNCATE, field="metadata.tags", value=TAGS_MAX_TOTAL_CHARS
        ),
    )


@rule(id="KIDS_FLAG_NOT_SET", severity=Severity.WARNING, field="metadata.made_for_kids")
def check_kids_flag_not_set(meta: VideoMetadata) -> Violation | None:
    """made_for_kids must be an explicit boolean, never left unset."""
    if meta.made_for_kids is not None:
        return None
    return Violation(
        rule_id="KIDS_FLAG_NOT_SET",
        severity=Severity.WARNING,
        field_path="metadata.made_for_kids",
        human_message=(
            "made_for_kids is unset; set it explicitly to true or false "
            "(this rule does not classify by content)."
        ),
        suggestion=Suggestion(action=Action.SET, field="metadata.made_for_kids", value=False),
    )


@rule(id="CLICKBAIT_PATTERN", severity=Severity.WARNING, field="metadata.title")
def check_clickbait_pattern(meta: VideoMetadata) -> Violation | None:
    """Title matches one of the documented clickbait patterns."""
    for pattern in CLICKBAIT_REGEXES:
        if pattern.search(meta.title):
            return Violation(
                rule_id="CLICKBAIT_PATTERN",
                severity=Severity.WARNING,
                field_path="metadata.title",
                human_message=(
                    f"Title matches a clickbait pattern ({pattern.pattern!r}); "
                    "consider rephrasing."
                ),
                suggestion=Suggestion(
                    action=Action.REPLACE_REGEX,
                    field="metadata.title",
                    pattern=pattern.pattern,
                    replacement="",
                ),
            )
    return None


def check_thumbnail_missing(
    meta: VideoMetadata, *, thumbnail_present: bool
) -> Violation | None:
    """No thumbnail accompanies the upload."""
    if thumbnail_present:
        return None
    return Violation(
        rule_id="THUMBNAIL_MISSING",
        severity=Severity.WARNING,
        field_path="thumbnail",
        human_message="No thumbnail accompanies this upload; a custom thumbnail is recommended.",
        suggestion=Suggestion(action=Action.SET, field="thumbnail", value=None),
    )


@rule(id="THUMBNAIL_MISSING", severity=Severity.WARNING, field="thumbnail")
def _thumbnail_missing_adapter(meta: VideoMetadata) -> Violation | None:
    """No thumbnail accompanies the upload."""
    return check_thumbnail_missing(meta, thumbnail_present=_thumbnail_present.get())


def set_thumbnail_context(present: bool) -> Token[bool]:
    """Bind the upload-time thumbnail flag for the duration of an evaluate() call.

    Returns the contextvar Token so the caller can reset it in a finally block.
    """
    return _thumbnail_present.set(present)


def reset_thumbnail_context(token: Token[bool]) -> None:
    """Restore the previous thumbnail-context value."""
    _thumbnail_present.reset(token)
