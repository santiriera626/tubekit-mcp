from __future__ import annotations

from tubekit.models.envelope import ErrorCode, ToolResultFailure, ToolResultSuccess
from tubekit.services.analytics import run_get_analytics


class _FakeAnalytics:
    def __init__(self, result: dict | None = None, error: Exception | None = None) -> None:  # type: ignore[type-arg]
        self._result = result
        self._error = error

    def query(self, *, channel_id: object, metrics: object, dimensions: object, start_date: object, end_date: object) -> dict:  # type: ignore[type-arg]
        if self._error:
            raise self._error
        return self._result  # type: ignore[return-value]


def test_get_analytics_returns_rows(make_deps) -> None:  # type: ignore[no-untyped-def]
    analytics = _FakeAnalytics(result={"columns": ["day", "views"], "rows": [["2026-05-01", 5]]})
    deps = make_deps(analytics=analytics)
    result = run_get_analytics(
        deps=deps, channel="alpha", metrics=["views"], dimensions=["day"],
        start_date="2026-05-01", end_date="2026-05-02", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["columns"] == ["day", "views"]
    assert result.data["rows"] == [["2026-05-01", 5]]


def test_get_analytics_uses_analytics_bucket(make_deps, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    seen: dict = {}  # type: ignore[type-arg]

    # **_extra so extending check_and_decrement's signature (attribution kwargs,
    # etc.) does not break a spy that only cares which bucket was charged.
    def spy_check(engine, *, bucket_key, channel_alias, tool, units, now_unix=None,  # type: ignore[no-untyped-def]
                  channels_sharing_bucket=None, **_extra):
        seen["bucket_key"] = bucket_key
        from tubekit.ratelimit.ledger import DecrementOutcome

        return DecrementOutcome(allowed=True, units_remaining=999, quota_warning=None)

    # The quota primitives now live in services/_common (audit #14); patch them there.
    monkeypatch.setattr("tubekit.services._common.check_and_decrement", spy_check)
    monkeypatch.setattr("tubekit.services._common.ensure_bucket", lambda *a, **k: None)
    analytics = _FakeAnalytics(result={"columns": [], "rows": []})
    deps = make_deps(analytics=analytics)
    run_get_analytics(
        deps=deps, channel="alpha", metrics=["views"], dimensions=[],
        start_date="2026-05-01", end_date="2026-05-02", actor=("stdio", "local"),
    )
    assert seen["bucket_key"].endswith("#analytics")


def test_get_analytics_unknown_channel_is_validation_error(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.models.envelope import ErrorCode as _EC

    deps = make_deps(analytics=_FakeAnalytics(result={"columns": [], "rows": []}))
    result = run_get_analytics(
        deps=deps, channel="ghost", metrics=["views"], dimensions=[],
        start_date="2026-05-01", end_date="2026-05-02", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is _EC.VALIDATION_ERROR


def test_get_analytics_missing_credential_is_oauth_expired(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.models.envelope import ErrorCode as _EC
    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(
        analytics=_FakeAnalytics(result={"columns": [], "rows": []}), store=InMemoryTokenStore()
    )
    result = run_get_analytics(
        deps=deps, channel="alpha", metrics=["views"], dimensions=[],
        start_date="2026-05-01", end_date="2026-05-02", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is _EC.OAUTH_CHANNEL_EXPIRED


def test_get_analytics_missing_credential_does_not_charge_quota(make_deps, engine) -> None:  # type: ignore[no-untyped-def]
    """OAuth pre-flight precedes the analytics-bucket decrement (audit #3): a
    missing credential leaves quota_ledger untouched."""
    from sqlalchemy import text

    from tubekit.models.envelope import ErrorCode as _EC
    from tubekit.oauth.in_memory import InMemoryTokenStore

    deps = make_deps(
        analytics=_FakeAnalytics(result={"columns": [], "rows": []}), store=InMemoryTokenStore()
    )
    result = run_get_analytics(
        deps=deps, channel="alpha", metrics=["views"], dimensions=[],
        start_date="2026-05-01", end_date="2026-05-02", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is _EC.OAUTH_CHANNEL_EXPIRED
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM quota_ledger")).scalar() == 0


def test_get_analytics_oauth_expired(make_deps) -> None:  # type: ignore[no-untyped-def]
    from tubekit.upstream.errors import OAuthExpiredError

    analytics = _FakeAnalytics(
        error=OAuthExpiredError(
            operation="youtubeAnalytics.reports.query", http_status=403, message="x"
        )
    )
    deps = make_deps(analytics=analytics)
    result = run_get_analytics(
        deps=deps, channel="alpha", metrics=["views"], dimensions=[],
        start_date="2026-05-01", end_date="2026-05-02", actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultFailure)
    assert result.error.code is ErrorCode.OAUTH_CHANNEL_EXPIRED
