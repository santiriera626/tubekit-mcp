"""HTTP Bearer-token authentication + per-token rate limiting (ADR D7, D8).

This middleware runs BEFORE the tool body, so all its failures are JSON-RPC
errors (D8 dividing line), codes -32001..-32006. It hashes the incoming token,
looks it up by hash, compares in constant time, enforces revocation/expiry, the
AND-scope (channel AND tool), and a per-token rate limit, then appends an
auth.token_used audit event with the client IP truncated to /24.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Engine

from tubekit.audit.events import auth_token_used
from tubekit.audit.log import append_event
from tubekit.models.cfg import TokenScope

# Tools that legitimately take no `channel` argument: the gate authorizes them
# by tool alone, and the SERVICE filters channels by the stamped TokenScope
# (a gate-level exemption without service-side filtering would leak
# cross-channel stats to channel-scoped tokens).
CHANNELLESS_TOOLS = frozenset(
    {"get_portfolio_report", "get_comments_digest", "tubekit.health"}
)


class JsonRpcCode(IntEnum):
    AUTH_REQUIRED = -32001
    AUTH_INVALID = -32002
    AUTH_REVOKED = -32003
    AUTH_EXPIRED = -32004
    AUTH_INSUFFICIENT_SCOPE = -32005
    RATE_LIMIT_PER_TOKEN = -32006


@dataclass
class AuthError(Exception):
    code: JsonRpcCode
    message: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class Principal:
    token_id: str
    scope: TokenScope


def client_ip_prefix_24(ip: str) -> str:
    """Truncate an IPv4 address to its /24 network (PII minimization, D7)."""
    addr = ipaddress.ip_address(ip)
    net = ipaddress.ip_network(f"{addr}/24", strict=False)
    return str(net)


# Ceiling on audited rejections per token per minute. Enough to see a probe
# starting; far too few to be worth using as a write primitive.
_DENIED_AUDIT_PER_MIN = 5


class _SlidingWindow:
    """Per-token in-memory sliding-window counters for /min and /day limits."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: dict[str, list[float]] = {}

    def hit_and_check(
        self, token_id: str, *, per_min: int | None, per_day: int | None, now: float
    ) -> int | None:
        """Record a hit; return retry_after_seconds if a limit is exceeded, else None."""
        with self._lock:
            stamps = self._events.setdefault(token_id, [])
            day_ago = now - 86_400
            stamps[:] = [t for t in stamps if t >= day_ago]
            min_ago = now - 60
            in_min = sum(1 for t in stamps if t >= min_ago)
            in_day = len(stamps)
            # `default=`/the empty guard matter for a limit of 0: the branch is
            # then taken with no stamps recorded yet, and min() over an empty
            # sequence raised ValueError — a 500 out of the auth gate where a
            # clean denial belonged.
            if per_min is not None and in_min >= per_min:
                oldest_in_min = min((t for t in stamps if t >= min_ago), default=now)
                return max(0, int(oldest_in_min + 60 - now))
            if per_day is not None and in_day >= per_day:
                return max(0, int((stamps[0] if stamps else now) + 86_400 - now))
            stamps.append(now)
            return None


class TokenAuthenticator:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._windows = _SlidingWindow()


    def _audit(self, *, token_id: str, channel: str | None, tool: str,
               client_ip: str, outcome: str) -> None:
        """Append one `auth.token_used` row for an IDENTIFIED token.

        At most ``_DENIED_AUDIT_PER_MIN`` rejection rows per token per minute.

        Only outcomes where the token is known are audited. AUTH_REQUIRED and
        AUTH_INVALID have nothing to attribute a row to, and the per-token rate
        limit is deliberately left out: a row per rejected request would let a
        throttled token write to the sealed append-only chain without bound,
        which is the one thing the limiter exists to prevent.
        """
        # Rejections run BEFORE the rate limiter, so without a cap of their own a
        # revoked or out-of-scope token could append one sealed row per attempt —
        # the very flood this method's docstring says it avoids, reached through
        # another door. Its own window, keyed apart from the token's (token_ids
        # are base32, so ':' cannot collide). The successful path stays uncapped:
        # it is already bounded by the token's real rate limit further down.
        if outcome != "ok" and self._windows.hit_and_check(
            f"denied:{token_id}",
            per_min=_DENIED_AUDIT_PER_MIN,
            per_day=None,
            now=time.time(),
        ) is not None:
            return
        event_type, payload = auth_token_used(
            tool=tool, client_ip=client_ip, outcome=outcome
        )
        append_event(
            self._engine,
            event_type=event_type,
            channel_alias=channel,
            channel_id=None,
            actor_type="http_token",
            actor_id=token_id,
            payload=payload,
        )

    def authenticate(
        self,
        *,
        header: str | None,
        tool: str,
        channel: str | None,
        client_ip: str,
        meter: bool = True,
    ) -> Principal:
        """Validate the Bearer token and return its :class:`Principal`.

        ``meter=False`` (the healthz probe) skips the SIDE EFFECTS only — the
        rate-limit window, the success ``auth.token_used`` row and the
        ``last_used_at`` bump. Every check still runs: a monitor polling
        /healthz every 5s must not hold the token at its per-minute limit
        (starving real calls with -32006) nor grow the append-only chain by one
        sealed row per poll. Failure outcomes keep their audit rows — those are
        the security signal, and the ``denied:`` window already caps them.
        """
        if not header or not header.startswith("Bearer "):
            raise AuthError(JsonRpcCode.AUTH_REQUIRED, "Authorization: Bearer token required")
        plain = header.removeprefix("Bearer ").strip()
        if not plain.startswith("tk_"):
            raise AuthError(JsonRpcCode.AUTH_INVALID, "malformed token")

        sha = hashlib.sha256(plain.encode()).hexdigest()
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT token_id, sha256_token, allowed_channels, allowed_tools,
                           rate_limit_per_min, rate_limit_per_day, expires_at, revoked_at
                    FROM api_tokens WHERE sha256_token = :sha
                    """
                ),
                {"sha": sha},
            ).fetchone()

        if row is None or not secrets.compare_digest(row.sha256_token, sha):
            raise AuthError(JsonRpcCode.AUTH_INVALID, "unknown token")

        now = time.time()
        if row.revoked_at is not None:
            self._audit(token_id=row.token_id, channel=channel, tool=tool,
                        client_ip=client_ip, outcome="revoked")
            raise AuthError(JsonRpcCode.AUTH_REVOKED, "token revoked")
        if row.expires_at is not None and row.expires_at <= now:
            self._audit(token_id=row.token_id, channel=channel, tool=tool,
                        client_ip=client_ip, outcome="expired")
            raise AuthError(JsonRpcCode.AUTH_EXPIRED, "token expired")

        scope = TokenScope(
            allowed_channels=json.loads(row.allowed_channels),
            allowed_tools=json.loads(row.allowed_tools),
        )
        # A channel-less call to a CHANNELLESS_TOOLS entry is exempt from the
        # channel dimension only; the tool dimension is still enforced, and the
        # SERVICE narrows results to allowed_channels via the stamped TokenScope.
        # Any call carrying a channel, or to a non-exempt tool, must satisfy both.
        channel_exempt = channel is None and tool in CHANNELLESS_TOOLS
        channel_ok = channel_exempt or TokenScope._matches(
            scope.allowed_channels, channel or ""
        )
        tool_ok = TokenScope._matches(scope.allowed_tools, tool)
        if not (channel_ok and tool_ok):
            missing = []
            if not channel_ok:
                missing.append("channel")
            if not tool_ok:
                missing.append("tool")
            self._audit(token_id=row.token_id, channel=channel, tool=tool,
                        client_ip=client_ip, outcome="scope_denied")
            raise AuthError(
                JsonRpcCode.AUTH_INSUFFICIENT_SCOPE,
                "token scope does not permit this call",
                {"required_scope": missing, "channel": channel, "tool": tool},
            )

        if meter:
            retry_after = self._windows.hit_and_check(
                row.token_id,
                per_min=row.rate_limit_per_min,
                per_day=row.rate_limit_per_day,
                now=now,
            )
            if retry_after is not None:
                raise AuthError(
                    JsonRpcCode.RATE_LIMIT_PER_TOKEN,
                    "per-token rate limit exceeded",
                    {"retry_after_seconds": retry_after},
                )

            # Same builder as the failure outcomes above, so every auth.token_used
            # row has one shape. The last_used_at UPDATE runs in its own transaction.
            self._audit(token_id=row.token_id, channel=channel, tool=tool,
                        client_ip=client_ip, outcome="ok")
            with self._engine.begin() as conn:
                conn.execute(
                    text("UPDATE api_tokens SET last_used_at = :now WHERE token_id = :tid"),
                    {"now": int(now), "tid": row.token_id},
                )

        return Principal(token_id=row.token_id, scope=scope)
