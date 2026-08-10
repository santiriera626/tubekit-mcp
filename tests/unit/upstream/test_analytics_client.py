from __future__ import annotations

from typing import Any

import pytest

from tubekit.upstream.analytics_client import AnalyticsClient


class _Exec:
    def __init__(self, *, result: object = None, error: Exception | None = None) -> None:
        self._result = result
        self._error = error
        self.calls = 0

    def execute(self) -> object:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return self._result


class _Reports:
    def __init__(self, executable: object) -> None:
        self._executable = executable
        self.query_kwargs: object = None

    def query(self, **kwargs: object) -> object:
        self.query_kwargs = kwargs
        return self._executable


class _Service:
    def __init__(self, reports: object) -> None:
        self._reports = reports

    def reports(self) -> object:
        return self._reports


def _http_error(status: int) -> Exception:
    from googleapiclient.errors import HttpError

    class _Resp:
        def __init__(self, s: int) -> None:
            self.status = s
            self.reason = "e"

    return HttpError(resp=_Resp(status), content=b"{}")  # type: ignore[no-any-return]


def test_query_returns_columns_and_rows() -> None:
    payload = {
        "columnHeaders": [{"name": "day"}, {"name": "views"}],
        "rows": [["2026-05-01", 10], ["2026-05-02", 12]],
    }
    reports = _Reports(_Exec(result=payload))
    client = AnalyticsClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _Service(reports)
    )
    out = client.query(
        channel_id="UC1", metrics=["views"], dimensions=["day"],
        start_date="2026-05-01", end_date="2026-05-02",
    )
    assert out["columns"] == ["day", "views"]
    assert out["rows"] == [["2026-05-01", 10], ["2026-05-02", 12]]
    assert reports.query_kwargs["ids"] == "channel==UC1"  # type: ignore[index]


def test_missing_rows_returns_empty_list() -> None:
    reports = _Reports(_Exec(result={"columnHeaders": [{"name": "views"}]}))
    client = AnalyticsClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _Service(reports)
    )
    out = client.query(
        channel_id="UC1", metrics=["views"], dimensions=[], start_date="a", end_date="b"
    )
    assert out["rows"] == []


def test_403_maps_to_oauth_expired() -> None:
    from tubekit.upstream.errors import OAuthExpiredError

    reports = _Reports(_Exec(error=_http_error(403)))
    client = AnalyticsClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _Service(reports)
    )
    with pytest.raises(OAuthExpiredError):
        client.query(
            channel_id="UC1", metrics=["views"], dimensions=[], start_date="a", end_date="b"
        )


def _http_error_body(status: int, body: dict[str, Any]) -> Exception:
    import json

    from googleapiclient.errors import HttpError

    class _Resp:
        def __init__(self, s: int) -> None:
            self.status = s
            self.reason = "e"

    return HttpError(resp=_Resp(status), content=json.dumps(body).encode())  # type: ignore[no-any-return]


def test_403_access_not_configured_maps_to_api_not_enabled() -> None:
    # The Analytics API being DISABLED in the GCP project returns 403
    # accessNotConfigured — a config problem, not a dead OAuth grant. It must not
    # masquerade as oauth_channel_expired (which sends the operator re-consenting
    # a grant that is already fine).
    from tubekit.upstream.errors import ApiNotEnabled

    body = {
        "error": {
            "code": 403,
            "message": "YouTube Analytics API has not been used in project 1 ...",
            "errors": [{"reason": "accessNotConfigured", "domain": "usageLimits"}],
        }
    }
    reports = _Reports(_Exec(error=_http_error_body(403, body)))
    client = AnalyticsClient(
        refresh_token="1//x", scopes=["s"], build_service=lambda **_: _Service(reports)
    )
    with pytest.raises(ApiNotEnabled):
        client.query(
            channel_id="UC1", metrics=["views"], dimensions=[], start_date="a", end_date="b"
        )


def test_analytics_client_forwards_client_creds_to_build_service() -> None:
    captured: dict[str, object] = {}

    def fake_build(**kwargs: object) -> object:
        captured.update(kwargs)
        return object()

    AnalyticsClient(
        refresh_token="1//x",
        scopes=["s"],
        client_id="cid",
        client_secret="sec",
        build_service=fake_build,
    )
    assert captured["client_id"] == "cid"
    assert captured["client_secret"] == "sec"


def test_default_build_service_passes_client_creds_to_credentials(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import google.oauth2.credentials as gcreds
    import googleapiclient.discovery as disc

    from tubekit.upstream.analytics_client import _default_build_service

    captured: dict[str, object] = {}

    class _FakeCreds:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(gcreds, "Credentials", _FakeCreds)
    monkeypatch.setattr(disc, "build", lambda *a, **k: "service")
    svc = _default_build_service(
        refresh_token="1//x", scopes=["s"], client_id="cid", client_secret="sec"
    )
    assert svc == "service"
    assert captured["client_id"] == "cid"
    assert captured["client_secret"] == "sec"


def test_query_passes_filters_sort_max_results_currency() -> None:
    captured: dict = {}  # type: ignore[type-arg]

    class _FakeQuery:
        def execute(self) -> dict:  # type: ignore[type-arg]
            return {"columnHeaders": [{"name": "video"}], "rows": [["vid1", 10]]}

    class _FakeReports:
        def query(self, **kwargs: object) -> _FakeQuery:
            captured.update(kwargs)
            return _FakeQuery()

    class _FakeService:
        def reports(self) -> _FakeReports:
            return _FakeReports()

    client = AnalyticsClient(
        refresh_token="1//rt", scopes=[], build_service=lambda **_: _FakeService()
    )
    client.query(
        channel_id="UC1234567890", metrics=["views"], dimensions=["video"],
        start_date="2026-06-01", end_date="2026-06-28",
        filters="video==vid1", sort="-views", max_results=10, currency="USD",
    )
    assert captured["filters"] == "video==vid1"
    assert captured["sort"] == "-views"
    assert captured["maxResults"] == 10
    assert captured["currency"] == "USD"


def test_query_mixed_partial_optional_kwargs_omits_only_the_none_ones() -> None:
    # A mixed set: sort + currency are set, filters + max_results are None. Only
    # the None ones must be omitted from the upstream request (the set ones stay).
    captured: dict = {}  # type: ignore[type-arg]

    class _FakeQuery:
        def execute(self) -> dict:  # type: ignore[type-arg]
            return {"columnHeaders": [], "rows": []}

    class _FakeReports:
        def query(self, **kwargs: object) -> _FakeQuery:
            captured.update(kwargs)
            return _FakeQuery()

    class _FakeService:
        def reports(self) -> _FakeReports:
            return _FakeReports()

    client = AnalyticsClient(
        refresh_token="1//rt", scopes=[], build_service=lambda **_: _FakeService()
    )
    client.query(
        channel_id="UC1234567890", metrics=["views"], dimensions=["day"],
        start_date="2026-06-01", end_date="2026-06-28",
        sort="-views", currency="USD",
    )
    assert captured["sort"] == "-views"
    assert captured["currency"] == "USD"
    assert "filters" not in captured
    assert "maxResults" not in captured


def test_query_omits_optional_kwargs_when_none() -> None:
    captured: dict = {}  # type: ignore[type-arg]

    class _FakeQuery:
        def execute(self) -> dict:  # type: ignore[type-arg]
            return {"columnHeaders": [], "rows": []}

    class _FakeReports:
        def query(self, **kwargs: object) -> _FakeQuery:
            captured.update(kwargs)
            return _FakeQuery()

    class _FakeService:
        def reports(self) -> _FakeReports:
            return _FakeReports()

    client = AnalyticsClient(
        refresh_token="1//rt", scopes=[], build_service=lambda **_: _FakeService()
    )
    client.query(
        channel_id="UC1234567890", metrics=["views"], dimensions=[],
        start_date="2026-06-01", end_date="2026-06-28",
    )
    assert "filters" not in captured
    assert "sort" not in captured
    assert "maxResults" not in captured
    assert "currency" not in captured
