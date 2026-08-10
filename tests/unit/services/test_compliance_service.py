from __future__ import annotations

from tubekit.models.envelope import ToolResultSuccess
from tubekit.models.video import VideoMetadata
from tubekit.services.compliance import run_validation


def test_compliance_service_returns_success_report(make_deps, good_metadata) -> None:  # type: ignore[no-untyped-def]
    deps = make_deps()
    result = run_validation(
        deps=deps, channel="alpha", metadata=good_metadata,
        thumbnail_present=True, actor=("stdio", "local"),
    )
    assert isinstance(result, ToolResultSuccess)
    assert result.data["passed"] is True


def test_compliance_service_reports_violations_without_failing(make_deps) -> None:  # type: ignore[no-untyped-def]
    bad = VideoMetadata(
        title="",  # TITLE_EMPTY -> ERROR
        description="d",
        tags=[],
        ai_disclosure=True,
        made_for_kids=False,
        category_id="10",
    )
    deps = make_deps()
    result = run_validation(
        deps=deps, channel="alpha", metadata=bad,
        thumbnail_present=True, actor=("stdio", "local"),
    )
    # The compliance tool itself does not "fail" — it returns the report as data.
    assert isinstance(result, ToolResultSuccess)
    assert result.data["passed"] is False
    assert any(v["rule_id"] == "TITLE_EMPTY" for v in result.data["violations"])


def test_compliance_service_appends_audit_event(make_deps, good_metadata, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    appended: list[dict[str, object]] = []
    monkeypatch.setattr(
        "tubekit.services.compliance.append_event",
        lambda engine, **kw: appended.append(kw) or 1,  # type: ignore[func-returns-value]
    )
    deps = make_deps()
    run_validation(
        deps=deps, channel="alpha", metadata=good_metadata,
        thumbnail_present=False, actor=("http_token", "tok-123"),
    )
    evt = next(e for e in appended if e["event_type"] == "compliance.validation_run")
    assert evt["payload"]["passed"] is True  # type: ignore[index]
    assert "input_sha256" in evt["payload"]  # type: ignore[operator]
    # actor is threaded into the audit append:
    assert evt["actor_type"] == "http_token"
    assert evt["actor_id"] == "tok-123"
