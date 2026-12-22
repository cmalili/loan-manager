"""Prometheus's HTTP API, read-only: queries, alerts and rules (item 12).

The monitoring server reaches Prometheus at 127.0.0.1:19090, the port the
lmops-prometheus container publishes (item 11a, design section 9). Only read
endpoints are used, and the container offers no admin or lifecycle API (D50).

Every failure becomes an `OpsError` an agent can act on: Prometheus not
answering or failing is UPSTREAM_UNAVAILABLE (retry later), and a query it
rejects is INVALID_INPUT carrying Prometheus's own explanation.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import httpx2

from ops.common.errors import ErrorCode, OpsError

# How long Prometheus may spend on one query before it gives up.
QUERY_TIMEOUT_S = 10


class PrometheusClient:
    def __init__(
        self,
        base_url: str,
        *,
        http: httpx2.AsyncClient | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = http or httpx2.AsyncClient(timeout=timeout_s)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
    ) -> tuple[Any, list[str]]:
        """The `data` of Prometheus's answer, and its warnings."""
        url = f"{self.base_url}{path}"
        try:
            if method == "POST":
                response = await self._http.post(url, data=dict(params or {}))
            else:
                response = await self._http.get(url, params=params)
        except httpx2.TimeoutException as err:
            raise _unavailable(
                f"Prometheus didn't answer in time ({type(err).__name__})."
            ) from err
        except httpx2.TransportError as err:
            raise _unavailable(
                f"Prometheus isn't reachable at {self.base_url} ({type(err).__name__})."
            ) from err
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise _unavailable(
                f"Prometheus answered HTTP {response.status_code} without its usual JSON."
            )
        if body.get("status") != "success":
            kind = str(body.get("errorType") or "")
            message = str(body.get("error") or "no reason given")[:500]
            if response.status_code == 400 or kind == "bad_data":
                raise OpsError(
                    ErrorCode.INVALID_INPUT,
                    f"Prometheus rejected the query: {message}",
                    remediation="Fix the PromQL (the monitoring://metrics resource "
                    "lists the metrics and example queries), then call again.",
                )
            if response.status_code == 422 or kind in ("execution", "timeout"):
                raise OpsError(
                    ErrorCode.INVALID_INPUT,
                    f"Prometheus couldn't run the query: {message}",
                    remediation="Narrow it: a shorter range, a larger step, fewer series.",
                )
            raise _unavailable(
                f"Prometheus answered HTTP {response.status_code}: {kind or 'error'}: {message}"
            )
        warnings = [str(w)[:300] for w in body.get("warnings") or []]
        warnings += [str(i)[:300] for i in body.get("infos") or []]
        return body.get("data"), warnings[:10]

    async def query(
        self, expr: str, *, at: float | None = None
    ) -> tuple[Any, list[str]]:
        params: dict[str, Any] = {"query": expr, "timeout": f"{QUERY_TIMEOUT_S}s"}
        if at is not None:
            params["time"] = f"{at:.3f}"
        return await self._call("POST", "/api/v1/query", params)

    async def query_range(
        self, expr: str, *, start: float, end: float, step_s: int
    ) -> tuple[Any, list[str]]:
        return await self._call(
            "POST",
            "/api/v1/query_range",
            {
                "query": expr,
                "start": f"{start:.3f}",
                "end": f"{end:.3f}",
                "step": f"{step_s}s",
                "timeout": f"{QUERY_TIMEOUT_S}s",
            },
        )

    async def alerts(self) -> list[dict[str, Any]]:
        """Active alerts: pending (waiting out their `for`) and firing."""
        data, _ = await self._call("GET", "/api/v1/alerts")
        alerts = (data or {}).get("alerts") if isinstance(data, dict) else None
        if not isinstance(alerts, list):
            raise _unavailable("Prometheus's alerts answer had no list of alerts.")
        return [a for a in alerts if isinstance(a, dict)]

    async def alert_rules(self) -> list[dict[str, Any]]:
        """Rule groups with their alerting rules: health, state, last error."""
        data, _ = await self._call("GET", "/api/v1/rules", {"type": "alert"})
        groups = (data or {}).get("groups") if isinstance(data, dict) else None
        if not isinstance(groups, list):
            raise _unavailable("Prometheus's rules answer had no list of groups.")
        return [g for g in groups if isinstance(g, dict)]

    async def build_info(self) -> dict[str, Any]:
        data, _ = await self._call("GET", "/api/v1/status/buildinfo")
        return data if isinstance(data, dict) else {}


def _unavailable(message: str) -> OpsError:
    return OpsError(
        ErrorCode.UPSTREAM_UNAVAILABLE,
        message,
        remediation="Retry in a minute. If it lasts, check the container as lmops: "
        "docker ps --filter name=lmops-prometheus; docker logs lmops-prometheus.",
    )
