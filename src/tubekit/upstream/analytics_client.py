"""YouTube Analytics API wrapper (ADR D9, §3.6).

Mirrors YouTubeClient's discipline: a single ``youtubeAnalytics.<operation>``
manual span, one retry on transient status, error taxonomy mapping. Analytics
quota is a distinct bucket (#analytics) accounted by the service layer.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from opentelemetry import trace

from tubekit.upstream._client_base import build_google_service, call_with_retry

_tracer = trace.get_tracer("tubekit.upstream.analytics")


def _default_build_service(
    *,
    refresh_token: str,
    scopes: list[str],
    client_id: str | None = None,
    client_secret: str | None = None,
) -> Any:
    return build_google_service(
        service="youtubeAnalytics",
        version="v2",
        refresh_token=refresh_token,
        scopes=scopes,
        client_id=client_id,
        client_secret=client_secret,
    )


class AnalyticsClient:
    def __init__(
        self,
        *,
        refresh_token: str,
        scopes: list[str],
        client_id: str | None = None,
        client_secret: str | None = None,
        build_service: Callable[..., Any] = _default_build_service,
    ) -> None:
        self._service = build_service(
            refresh_token=refresh_token,
            scopes=scopes,
            client_id=client_id,
            client_secret=client_secret,
        )

    def _call(self, operation: str, request_factory: Callable[[], Any]) -> Any:
        return call_with_retry(
            tracer=_tracer, api="youtubeAnalytics", operation=operation,
            request_factory=request_factory,
        )

    def query(
        self,
        *,
        channel_id: str,
        metrics: list[str],
        dimensions: list[str],
        start_date: str,
        end_date: str,
        filters: str | None = None,
        sort: str | None = None,
        max_results: int | None = None,
        currency: str | None = None,
    ) -> dict[str, Any]:
        def factory() -> Any:
            # Optional params are omitted entirely when None: the discovery
            # client serialises explicit None values into the request for some
            # parameters, and the API rejects them.
            kwargs: dict[str, Any] = {
                "ids": f"channel=={channel_id}",
                "startDate": start_date,
                "endDate": end_date,
                "metrics": ",".join(metrics),
                "dimensions": ",".join(dimensions) if dimensions else None,
            }
            if filters is not None:
                kwargs["filters"] = filters
            if sort is not None:
                kwargs["sort"] = sort
            if max_results is not None:
                kwargs["maxResults"] = max_results
            if currency is not None:
                kwargs["currency"] = currency
            return self._service.reports().query(**kwargs)

        result = self._call("reports.query", factory)
        columns = [h["name"] for h in result.get("columnHeaders", [])]
        rows = result.get("rows", [])
        return {"columns": columns, "rows": rows}
