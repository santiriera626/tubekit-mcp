from __future__ import annotations

import hashlib
import time

import pytest
from sqlalchemy import text

from tubekit.db import make_engine
from tubekit.transport.auth_middleware import (
    AuthError,
    JsonRpcCode,
    TokenAuthenticator,
    client_ip_prefix_24,
)


def _seed_token(engine, *, token_id, plain, channels, tools, **kw) -> None:  # type: ignore[no-untyped-def]
    sha = hashlib.sha256(plain.encode()).hexdigest()
    cols = {
        "token_id": token_id,
        "name": token_id,
        "sha256_token": sha,
        "allowed_channels": channels,
        "allowed_tools": tools,
        "rate_limit_per_min": kw.get("rate_limit_per_min"),
        "rate_limit_per_day": kw.get("rate_limit_per_day"),
        "created_at": kw.get("created_at", int(time.time())),
        "expires_at": kw.get("expires_at"),
        "revoked_at": kw.get("revoked_at"),
        "revoked_reason": kw.get("revoked_reason"),
    }
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO api_tokens
                (token_id, name, sha256_token, allowed_channels, allowed_tools,
                 rate_limit_per_min, rate_limit_per_day, created_at, expires_at,
                 revoked_at, revoked_reason)
                VALUES (:token_id, :name, :sha256_token, :allowed_channels, :allowed_tools,
                 :rate_limit_per_min, :rate_limit_per_day, :created_at, :expires_at,
                 :revoked_at, :revoked_reason)
                """
            ),
            cols,
        )


@pytest.fixture
def engine(migrate_db, tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    db = tmp_path / "state.db"
    monkeypatch.setenv("TUBEKIT_STATE_DB_PATH", str(db))
    migrate_db(db)
    return make_engine(str(db))


def test_missing_header_is_auth_required(engine) -> None:  # type: ignore[no-untyped-def]
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header=None, tool="upload_video", channel="alpha", client_ip="1.2.3.4")
    assert exc.value.code == JsonRpcCode.AUTH_REQUIRED


def test_unknown_token_is_auth_invalid(engine) -> None:  # type: ignore[no-untyped-def]
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(
            header="Bearer tk_unknown", tool="upload_video", channel="alpha", client_ip="1.2.3.4"
        )
    assert exc.value.code == JsonRpcCode.AUTH_INVALID


def test_revoked_token(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t1", plain="tk_revoked", channels='["*"]', tools='["*"]',
                revoked_at=1, revoked_reason="leak")
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header="Bearer tk_revoked", tool="upload_video", channel="alpha",
                          client_ip="1.2.3.4")
    assert exc.value.code == JsonRpcCode.AUTH_REVOKED


def test_expired_token(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t2", plain="tk_expired", channels='["*"]', tools='["*"]',
                expires_at=1)
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header="Bearer tk_expired", tool="upload_video", channel="alpha",
                          client_ip="1.2.3.4")
    assert exc.value.code == JsonRpcCode.AUTH_EXPIRED


def test_insufficient_scope_lists_required(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t3", plain="tk_scoped",
                channels='["alpha"]', tools='["validate_compliance"]')
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header="Bearer tk_scoped", tool="upload_video", channel="beta",
                          client_ip="1.2.3.4")
    assert exc.value.code == JsonRpcCode.AUTH_INSUFFICIENT_SCOPE
    assert "channel" in exc.value.data["required_scope"]
    assert "tool" in exc.value.data["required_scope"]


def test_valid_token_returns_principal_and_audits(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t4", plain="tk_ok", channels='["*"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    principal = auth.authenticate(header="Bearer tk_ok", tool="upload_video", channel="alpha",
                                  client_ip="203.0.113.77")
    assert principal.token_id == "t4"
    # auth.token_used appended with /24 IP, never the full IP.
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT payload_json FROM audit_events WHERE event_type='auth.token_used'")
        ).fetchone()
    assert row is not None
    assert "203.0.113.0/24" in row[0]
    assert "203.0.113.77" not in row[0]


def test_per_token_rate_limit_per_min(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t5", plain="tk_rl", channels='["*"]', tools='["*"]',
                rate_limit_per_min=2)
    auth = TokenAuthenticator(engine)
    for _ in range(2):
        auth.authenticate(header="Bearer tk_rl", tool="get_video_status", channel="alpha",
                          client_ip="1.2.3.4")
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header="Bearer tk_rl", tool="get_video_status", channel="alpha",
                          client_ip="1.2.3.4")
    assert exc.value.code == JsonRpcCode.RATE_LIMIT_PER_TOKEN
    assert exc.value.data["retry_after_seconds"] >= 0


def test_per_token_rate_limit_per_day(engine) -> None:  # type: ignore[no-untyped-def]
    """The per-DAY window was the suite's single uncovered branch — the surface
    whose job is throttling a leaked token must not regress unseen."""
    _seed_token(engine, token_id="t5d", plain="tk_rld", channels='["*"]', tools='["*"]',
                rate_limit_per_day=2)
    auth = TokenAuthenticator(engine)
    for _ in range(2):
        auth.authenticate(header="Bearer tk_rld", tool="get_video_status", channel="alpha",
                          client_ip="1.2.3.4")
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header="Bearer tk_rld", tool="get_video_status", channel="alpha",
                          client_ip="1.2.3.4")
    assert exc.value.code == JsonRpcCode.RATE_LIMIT_PER_TOKEN
    # The retry-after horizon is the day window, not the minute window.
    assert 0 <= exc.value.data["retry_after_seconds"] <= 86400


@pytest.mark.parametrize(
    "header",
    [
        "Bearer",            # no space, no token
        "Bearer   ",         # whitespace-only token
        "bearer tk_x",       # lowercase scheme
        "Basic dXNlcjpwdw==",  # wrong scheme entirely
        "Bearer nk_x",       # non-tk_ prefix
        "tk_bare-token",     # bare token without a scheme
    ],
)
def test_malformed_authorization_variants_are_denied(engine, header) -> None:  # type: ignore[no-untyped-def]
    """Every malformed Authorization shape must land in a typed denial —
    a parsing refactor must not misclassify one into a 500 or a pass."""
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header=header, tool="get_video_status", channel="alpha",
                          client_ip="1.2.3.4")
    assert exc.value.code in (JsonRpcCode.AUTH_REQUIRED, JsonRpcCode.AUTH_INVALID)


def test_unmetered_probe_consumes_no_budget_and_writes_nothing(engine) -> None:  # type: ignore[no-untyped-def]
    """authenticate(meter=False) — the healthz probe — must not eat the token's
    window, append auth.token_used rows, or bump last_used_at.

    A monitor polling /healthz every 5s against per_min=30 held the token
    permanently at its limit (real tools/call requests got -32006 while healthz
    silently degraded), and the append-only chain grew one row per poll.
    """
    _seed_token(engine, token_id="t9", plain="tk_probe", channels='["*"]', tools='["*"]',
                rate_limit_per_min=2)
    auth = TokenAuthenticator(engine)
    for _ in range(5):
        principal = auth.authenticate(
            header="Bearer tk_probe", tool="tubekit.health", channel=None,
            client_ip="1.2.3.4", meter=False,
        )
    assert principal.token_id == "t9"

    # The probes left the whole window intact: both funded calls still pass.
    for _ in range(2):
        auth.authenticate(header="Bearer tk_probe", tool="get_video_status", channel="alpha",
                          client_ip="1.2.3.4")

    with engine.connect() as conn:
        used_rows = conn.execute(
            text(
                "SELECT payload_json FROM audit_events "
                "WHERE event_type='auth.token_used' AND actor_id='t9'"
            )
        ).fetchall()
    # Only the two metered calls are audited; no row mentions the probe tool.
    assert len(used_rows) == 2
    assert all("tubekit.health" not in r[0] for r in used_rows)


def test_unmetered_probe_still_validates_the_token(engine) -> None:  # type: ignore[no-untyped-def]
    """meter=False skips the SIDE EFFECTS, never the checks: a revoked token
    must keep failing the probe (that is the degrade-to-public signal)."""
    _seed_token(engine, token_id="t10", plain="tk_dead", channels='["*"]', tools='["*"]',
                revoked_at=1, revoked_reason="leak")
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError) as exc:
        auth.authenticate(header="Bearer tk_dead", tool="tubekit.health", channel=None,
                          client_ip="1.2.3.4", meter=False)
    assert exc.value.code == JsonRpcCode.AUTH_REVOKED


def test_unmetered_probe_does_not_touch_last_used_at(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t11", plain="tk_idle", channels='["*"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    auth.authenticate(header="Bearer tk_idle", tool="tubekit.health", channel=None,
                      client_ip="1.2.3.4", meter=False)
    with engine.connect() as conn:
        last_used = conn.execute(
            text("SELECT last_used_at FROM api_tokens WHERE token_id='t11'")
        ).scalar_one()
    # last_used_at answers "is this token still needed?" — a monitor's probe
    # must not make an abandoned token look alive.
    assert last_used is None


def test_constant_time_compare_used(engine, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import secrets

    calls = {"n": 0}
    real = secrets.compare_digest

    def _counting(a, b):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return real(a, b)

    monkeypatch.setattr(secrets, "compare_digest", _counting)
    _seed_token(engine, token_id="t6", plain="tk_ct", channels='["*"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    auth.authenticate(header="Bearer tk_ct", tool="get_video_status", channel="alpha",
                      client_ip="1.2.3.4")
    assert calls["n"] >= 1


def test_client_ip_prefix_24() -> None:
    assert client_ip_prefix_24("203.0.113.77") == "203.0.113.0/24"
    assert client_ip_prefix_24("10.20.30.40") == "10.20.30.0/24"


def _auth_rows(engine) -> list[str]:  # type: ignore[no-untyped-def]
    with engine.connect() as conn:
        return [
            r[0]
            for r in conn.execute(
                text("SELECT payload_json FROM audit_events WHERE event_type='auth.token_used'")
            )
        ]


def test_a_revoked_token_leaves_a_trace_in_the_audit_chain(engine) -> None:  # type: ignore[no-untyped-def]
    """A rejected call by an IDENTIFIED token is exactly what an audit is for.

    Only successful authentications were recorded, so someone probing with a
    leaked-and-revoked token produced no trace at all — the chain showed a quiet
    period, not an attack.
    """
    _seed_token(engine, token_id="t90", plain="tk_rev2", channels='["*"]', tools='["*"]',
                revoked_at=1, revoked_reason="leak")
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError):
        auth.authenticate(header="Bearer tk_rev2", tool="upload_video", channel="alpha",
                          client_ip="203.0.113.77")

    rows = _auth_rows(engine)
    assert len(rows) == 1
    assert '"outcome":"revoked"' in rows[0].replace(" ", "")
    assert "203.0.113.0/24" in rows[0]
    assert "203.0.113.77" not in rows[0]


def test_an_expired_token_is_audited(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t91", plain="tk_exp2", channels='["*"]', tools='["*"]',
                expires_at=1)
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError):
        auth.authenticate(header="Bearer tk_exp2", tool="upload_video", channel="alpha",
                          client_ip="203.0.113.77")

    assert '"outcome":"expired"' in _auth_rows(engine)[0].replace(" ", "")


def test_a_scope_denial_is_audited(engine) -> None:  # type: ignore[no-untyped-def]
    _seed_token(engine, token_id="t92", plain="tk_scope2", channels='["other"]', tools='["*"]')
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError):
        auth.authenticate(header="Bearer tk_scope2", tool="upload_video", channel="alpha",
                          client_ip="203.0.113.77")

    assert '"outcome":"scope_denied"' in _auth_rows(engine)[0].replace(" ", "")


def test_an_unknown_token_is_not_audited(engine) -> None:  # type: ignore[no-untyped-def]
    """Nothing to attribute the row to, so there is no row to write."""
    auth = TokenAuthenticator(engine)
    with pytest.raises(AuthError):
        auth.authenticate(header="Bearer tk_nobody", tool="upload_video", channel="alpha",
                          client_ip="203.0.113.77")

    assert _auth_rows(engine) == []


def test_a_rate_limited_token_is_deliberately_not_audited(engine) -> None:  # type: ignore[no-untyped-def]
    """Auditing this would hand a throttled token unlimited writes to the chain.

    The rate limiter exists to bound what a token can make the server do; a row
    per rejected request would make the sealed, append-only audit table the one
    thing it cannot bound. One `ok` row is written by the call that got through.
    """
    _seed_token(engine, token_id="t93", plain="tk_rl2", channels='["*"]', tools='["*"]',
                rate_limit_per_min=1)
    auth = TokenAuthenticator(engine)
    auth.authenticate(header="Bearer tk_rl2", tool="upload_video", channel="alpha",
                      client_ip="203.0.113.77")
    for _ in range(5):
        with pytest.raises(AuthError):
            auth.authenticate(header="Bearer tk_rl2", tool="upload_video", channel="alpha",
                              client_ip="203.0.113.77")

    rows = _auth_rows(engine)
    assert len(rows) == 1
    assert '"outcome":"ok"' in rows[0].replace(" ", "")


def test_denied_audit_rows_are_capped_so_a_bad_token_cannot_flood_the_chain(engine) -> None:  # type: ignore[no-untyped-def]
    """Auditing rejections must not become the unbounded write it was meant to avoid.

    The three audited failure branches run BEFORE the rate limiter, so a token
    that is revoked or out of scope could hammer the endpoint and append one
    sealed row per attempt — exactly the flood the limiter exists to stop, only
    reached through a different door.
    """
    _seed_token(engine, token_id="t94", plain="tk_flood", channels='["other"]', tools='["*"]',
                rate_limit_per_min=1)
    auth = TokenAuthenticator(engine)

    for _ in range(50):
        with pytest.raises(AuthError):
            auth.authenticate(header="Bearer tk_flood", tool="upload_video", channel="alpha",
                              client_ip="203.0.113.77")

    rows = _auth_rows(engine)
    assert 0 < len(rows) <= 5, f"50 rejections wrote {len(rows)} rows into the sealed chain"


def test_a_zero_rate_limit_denies_instead_of_crashing(engine) -> None:  # type: ignore[no-untyped-def]
    """A limit of 0 means "no calls", not "500 on the first one".

    The branch is taken before any stamp is recorded, and `min()` over the empty
    sequence raised ValueError straight out of the auth gate.
    """
    _seed_token(engine, token_id="t95", plain="tk_zero", channels='["*"]', tools='["*"]',
                rate_limit_per_min=0)
    auth = TokenAuthenticator(engine)

    with pytest.raises(AuthError) as excinfo:
        auth.authenticate(header="Bearer tk_zero", tool="upload_video", channel="alpha",
                          client_ip="203.0.113.77")

    assert excinfo.value.code is JsonRpcCode.RATE_LIMIT_PER_TOKEN
