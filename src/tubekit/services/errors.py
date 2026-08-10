"""Map domain exceptions to the D8 tool-error envelope (Plan 00 Seam 11).

Single place where exception → ErrorCode translation lives, so every service
maps failures identically (ADR D8). FastMCP-free (ADR D10).
"""

from __future__ import annotations

from typing import Any

from tubekit.idempotency.errors import IdempotencyConflict
from tubekit.idempotency.ledger import InvalidIdempotencyKey
from tubekit.models.compliance import ComplianceReport
from tubekit.models.envelope import ErrorCode, ToolError, ToolResultFailure
from tubekit.oauth.errors import ChannelOAuthExpired, CredentialUndecryptable
from tubekit.ratelimit.errors import QuotaExceeded
from tubekit.upstream.errors import ApiNotEnabled, NotFound, OAuthExpiredError, UpstreamError


class ComplianceFailed(Exception):
    """A compliance gate blocked the operation (-> COMPLIANCE_VIOLATION)."""

    def __init__(self, *, report: ComplianceReport) -> None:
        self.report = report
        super().__init__("compliance gate failed")


class ValidationError(Exception):
    """Bad caller input (e.g. unknown channel alias) (-> VALIDATION_ERROR)."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        self.message = message
        self.details = details or {}
        super().__init__(message)


class PreconditionFailed(Exception):
    """A required precondition is not met (-> PRECONDITION_FAILED).

    The deployment- or state-level "you cannot do this right now" signal (e.g.
    ingest brokering not configured, too many pending uploads). A marker so this
    code flows through the single ``to_tool_error`` mapping point (ADR D8) instead
    of being built inline at the call site (audit finding #16).
    """

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        self.message = message
        self.details = details or {}
        super().__init__(message)


def to_tool_error(exc: Exception) -> ToolResultFailure:
    """Translate a domain exception into a :class:`ToolResultFailure` (D8)."""
    if isinstance(exc, ComplianceFailed):
        # Plan 00 Seam 11 / Plan 05: the failure carries the violations + their
        # actionable suggestions at the top level of ``details`` (the
        # self-correction payload), alongside rule_count/metadata_sha256/passed.
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.COMPLIANCE_VIOLATION,
                message="Operation blocked: compliance did not pass.",
                details=exc.report.model_dump(mode="json"),
            )
        )
    if isinstance(exc, QuotaExceeded):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.QUOTA_EXCEEDED,
                message="YouTube API quota exhausted for this bucket.",
                details=exc.payload,
            )
        )
    if isinstance(exc, ChannelOAuthExpired):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.OAUTH_CHANNEL_EXPIRED,
                message="The channel's OAuth grant is invalid or expired; re-run setup-channel.",
                details={"channel_alias": exc.channel_alias, "token_fp": exc.token_fp},
            )
        )
    if isinstance(exc, CredentialUndecryptable):
        # Deliberately NOT oauth_channel_expired: "re-run setup-channel" would
        # overwrite a credential that the matching master key could still read.
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.PRECONDITION_FAILED,
                message=(
                    "The stored credential cannot be decrypted with the current "
                    "master key (mismatched master.key after a restore is the "
                    "usual cause)."
                ),
                details={
                    "channel_alias": exc.channel_alias,
                    "remediation": (
                        "Restore the master.key that matches this state.db if it "
                        "exists; only if it is lost, re-run `tubekit auth "
                        "setup-channel` to store a fresh grant."
                    ),
                },
            )
        )
    if isinstance(exc, IdempotencyConflict):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.IDEMPOTENCY_CONFLICT,
                message="idempotency_key reused with a different video. Use a new key.",
                details=exc.payload,
            )
        )
    # InvalidIdempotencyKey is a ValueError (bad caller input), mapped before the
    # generic ValidationError branch so a malformed key returns VALIDATION_ERROR
    # rather than escaping unmapped as a -32603 internal error (audit finding #6).
    if isinstance(exc, InvalidIdempotencyKey):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.VALIDATION_ERROR,
                message=str(exc),
                details={"field": "idempotency_key"},
            )
        )
    # Order matters: ApiNotEnabled/OAuthExpiredError/NotFound are UpstreamError
    # subclasses, so each must be checked before the generic UpstreamError branch.
    # ApiNotEnabled is a sibling of OAuthExpiredError (a 403 is not always OAuth):
    # a disabled GCP API must not be reported as an expired grant.
    if isinstance(exc, ApiNotEnabled):
        details: dict[str, Any] = {
            "operation": exc.operation,
            "http_status": exc.http_status,
            "reason": exc.reason,
        }
        if exc.help_url:
            details["help_url"] = exc.help_url
            details["suggestion"] = (
                f"The Google Cloud project has this API disabled. Enable it in the "
                f"Cloud console ({exc.help_url}), then retry."
            )
        else:
            details["suggestion"] = (
                "The Google Cloud project has this API disabled. Enable it in the "
                "Cloud console (APIs & Services -> Library), then retry."
            )
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.API_NOT_ENABLED,
                message="The Google Cloud project has this API disabled; enable it and retry.",
                details=details,
            )
        )
    if isinstance(exc, OAuthExpiredError):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.OAUTH_CHANNEL_EXPIRED,
                message="The channel's OAuth grant is invalid or expired; re-run setup-channel.",
                details={"operation": exc.operation, "http_status": exc.http_status},
            )
        )
    if isinstance(exc, NotFound):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.NOT_FOUND,
                message=exc.message,
                details={
                    "operation": exc.operation,
                    "http_status": exc.http_status,
                    "resource": exc.resource,
                },
            )
        )
    if isinstance(exc, UpstreamError):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.UPSTREAM_ERROR,
                message=exc.message,
                details={"operation": exc.operation, "http_status": exc.http_status},
            )
        )
    if isinstance(exc, ValidationError):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.VALIDATION_ERROR,
                message=exc.message,
                details=exc.details,
            )
        )
    if isinstance(exc, PreconditionFailed):
        return ToolResultFailure(
            error=ToolError(
                code=ErrorCode.PRECONDITION_FAILED,
                message=exc.message,
                details=exc.details,
            )
        )
    raise exc  # unmapped — caller/run_tool re-raises to JSON-RPC internal error
