"""Request-scoped principal handoff (ADR §3.10).

The HTTP auth gate resolves a Principal per request; the services need its
actor (audit attribution, D7) and token scope (the portfolio channel filter —
an AUTHORIZATION boundary). Stamping them onto the shared mutable ServiceDeps
raced between concurrently offloaded tool bodies, so they now travel in a
`ContextVar`: `AuthStampMiddleware` sets it for the duration of the call and
`run_tool` reads it back to build a per-request deps snapshot. Each asyncio
task owns its context copy — and `anyio.to_thread.run_sync` propagates it into
the worker thread — so overlapping requests cannot observe each other's
principal. In-process callers (stdio CLI) never set it; `None` means "use the
composition root's deps unchanged".
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tubekit.models.cfg import TokenScope


@dataclass(frozen=True)
class RequestPrincipal:
    """Transport-agnostic view of the authenticated caller.

    `actor` is the (actor_type, actor_id) audit attribution pair; `token_scope`
    is the calling token's channel/tool scope (None = unscoped caller).
    """

    actor: tuple[str, str]
    token_scope: TokenScope | None


_current: ContextVar[RequestPrincipal | None] = ContextVar(
    "tubekit_request_principal", default=None
)


def set_request_principal(principal: RequestPrincipal) -> Token[RequestPrincipal | None]:
    """Bind the request's principal to the current context; returns the reset token."""
    return _current.set(principal)


def reset_request_principal(token: Token[RequestPrincipal | None]) -> None:
    """Unbind a principal previously bound with :func:`set_request_principal`."""
    _current.reset(token)


def current_request_principal() -> RequestPrincipal | None:
    """The principal bound to the current context, or None for in-process callers."""
    return _current.get()
