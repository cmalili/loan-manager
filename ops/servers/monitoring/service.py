"""What the `monitoring` tools do, separate from MCP (item 12, docs/ops/monitoring-server.md).

- Alerts come from Prometheus's own alerts API, cached for 15 seconds. When
  Prometheus doesn't answer, the last good answer comes back marked stale
  (graceful degradation). An incident is opened only from a live read, never
  from the cache or an agent's word (threat T2, design D57).
- Metrics: PromQL with bounds on the range, the step, the series and the points.
- Delivery metrics: the exporter's `lmops_delivery_*` series (D55), plus the
  incidents' time to restore.
- Notifications go through ntfy. The server writes the title, cleans the
  text, allows links only to known places, and sends one notification per key
  within the de-dupe window (the record is in the ops store, D58).
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

from ops.common.cache import Freshness, TTLCache, combine
from ops.common.errors import ErrorCode, OpsError
from ops.common.incidents import (
    Incident,
    IncidentRepo,
    entry_marker,
    marker,
    timeline,
)
from ops.common.markdown import code as _code
from ops.common.markdown import prose as _prose
from ops.common.ntfy import NtfyClient
from ops.common.policy import Policy
from ops.common.prometheus import PrometheusClient
from ops.common.redact import redact
from ops.common.store import Store, StoreError
from ops.servers.monitoring.config import MonitoringSettings
from ops.servers.monitoring.models import (
    AlertInfo,
    AlertStatus,
    DeliveryMetrics,
    FreshnessInfo,
    IncidentEntry,
    IncidentInfo,
    IncidentList,
    IncidentResult,
    LeadTime,
    MetricsResult,
    NotificationList,
    NotificationRecord,
    NotificationResult,
    RuleProblem,
    SecurityAlert,
    SecurityAlertList,
    Series,
)

logger = logging.getLogger(__name__)

SEVERITIES = ("critical", "high", "medium", "low")
RANK = {name: i for i, name in enumerate(SEVERITIES)}
# Only these open incidents (design 4.4: critical opens one; a high alert may,
# when the monitoring agent judges it serious). Medium and low never do.
INCIDENT_SEVERITIES = frozenset({"critical", "high"})
PRIORITY = {"critical": 5, "high": 4, "medium": 3, "low": 2}
SEVERITY_TAG = {
    "critical": "rotating_light",
    "high": "warning",
    "medium": "large_orange_diamond",
    "low": "small_blue_diamond",
}
KINDS = ("alert", "resolved", "digest", "approval", "security", "test", "escalation")
KIND_TITLE = {
    "resolved": "Resolved",
    "digest": "Digest",
    "approval": "Approval needed",
    "security": "Security",
    "test": "Test",
    "escalation": "Needs you",  # item 13a: the incident agent hands over
}
KIND_TAG = {
    "resolved": "white_check_mark",
    "digest": "newspaper",
    "approval": "raised_hand",
    "security": "lock",
    "test": "test_tube",
    "escalation": "sos",
}
TTL = {"alerts": 15, "rules": 60, "incidents": 30, "delivery": 60}
# Grafana dashboards by rule group (item 11's provisioned uids).
DASHBOARDS = {
    "staging": "lm-ops-staging",
    "monitoring": "lm-ops-staging",
    "pipeline": "lm-ops-pipeline",
    "delivery": "lm-ops-delivery",
}
# query_pipeline_metrics' bounds (design 4.4: "bounded range and step").
MAX_RANGE_MINUTES = 30 * 24 * 60  # Prometheus keeps 30 days
MIN_STEP_S = 15
MAX_POINTS = 500
DEFAULT_POINTS = 120
MAX_SERIES = 30
MAX_LABELS = 12
MAX_LABEL_CHARS = 120
INCIDENT_LOCK = 7_000_003  # advisory lock: one incident opened at a time
MAX_ALERTS = 5
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_URL = re.compile(r"https?://[^\s<>\"')\]]+")
_TIME = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})$"
)


def parse_time(value: Any) -> float | None:
    """RFC 3339 as Prometheus and GitHub write it (Z, up to nanoseconds)."""
    found = _TIME.match(str(value or ""))
    if not found:
        return None
    base = datetime.strptime(found.group(1), "%Y-%m-%dT%H:%M:%S")
    zone = found.group(3)
    if zone == "Z":
        base = base.replace(tzinfo=timezone.utc)
    else:
        sign = 1 if zone[0] == "+" else -1
        hours, minutes = int(zone[1:3]), int(zone[4:6])
        base = base.replace(
            tzinfo=timezone(sign * timedelta(hours=hours, minutes=minutes))
        )
    stamp = base.timestamp()
    if stamp <= 0:  # Prometheus writes 0001-01-01 for "never"
        return None
    fraction = found.group(2)
    return stamp + (int(fraction[:6].ljust(6, "0")) / 1e6 if fraction else 0.0)


def _iso(stamp: float) -> str:
    return (
        datetime.fromtimestamp(stamp, timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _hhmm(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.1f} days"


def clean_line(text: str, limit: int) -> str:
    """One line of text: no control characters, collapsed spaces, cut to `limit`."""
    text = " ".join(_CONTROL.sub(" ", text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fresh(freshness: Freshness, now: float) -> FreshnessInfo:
    return FreshnessInfo(**freshness.to_dict(now))


def alert_fingerprint(labels: dict[str, Any]) -> str:
    """Stable for one alert: its name and labels, whatever their order."""
    text = json.dumps(sorted((str(k), str(v)) for k, v in labels.items()))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


class MonitoringService:
    def __init__(
        self,
        settings: MonitoringSettings,
        *,
        prometheus: PrometheusClient,
        incidents: IncidentRepo,
        ntfy: NtfyClient,
        store: Store | None,
        policy: Callable[[], Policy] | None = None,
        cache: TTLCache | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self.prometheus = prometheus
        self.incident_repo = incidents
        self.ntfy = ntfy
        self.store = store
        self._policy = policy
        self._clock = clock
        self.cache = cache or TTLCache(clock=clock)
        self._local_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self.prometheus.aclose()
        await self.incident_repo.github.aclose()
        await self.ntfy.aclose()

    def _approvers(self) -> tuple[str, ...]:
        return self._policy().approvals.approvers if self._policy else ()

    # ---- alerts ----------------------------------------------------------------

    async def _alerts(self) -> tuple[list[dict[str, Any]], Freshness]:
        return await self.cache.get("alerts", TTL["alerts"], self.prometheus.alerts)

    async def _rule_groups(self) -> tuple[list[dict[str, Any]], Freshness | None]:
        try:
            return await self.cache.get(
                "rules", TTL["rules"], self.prometheus.alert_rules
            )
        except OpsError as err:
            if err.code is not ErrorCode.UPSTREAM_UNAVAILABLE:
                raise
            return [], None

    async def _open_incidents(self) -> list[Incident] | None:
        """Open incidents, or None when GitHub can't be asked (alerts still work)."""
        try:
            found, _ = await self.cache.get(
                "incidents_open", TTL["incidents"], self.incident_repo.open_incidents
            )
            return found
        except OpsError as err:
            logger.warning("Open incidents unknown: %s", err.message)
            return None

    def _alert_info(
        self, raw: dict[str, Any], groups: dict[str, str], now: float
    ) -> AlertInfo:
        labels = {str(k): str(v) for k, v in (raw.get("labels") or {}).items()}
        name = labels.get("alertname", "unknown")
        annotations = raw.get("annotations") or {}
        since = parse_time(raw.get("activeAt"))
        others = {
            key: clean_line(value, MAX_LABEL_CHARS)
            for key, value in sorted(labels.items())
            if key not in ("alertname", "severity")
        }
        return AlertInfo(
            name=name,
            state="firing" if raw.get("state") == "firing" else "pending",
            severity=labels.get("severity") or "unknown",
            group=groups.get(name),
            active_since=_iso(since) if since else None,
            active_s=max(0, int(now - since)) if since else None,
            summary=clean_line(str(annotations.get("summary") or name), 300),
            description=clean_line(str(annotations.get("description") or ""), 600),
            runbook=clean_line(str(annotations["runbook"]), 60)
            if annotations.get("runbook")
            else None,
            labels=dict(list(others.items())[:MAX_LABELS]),
            value=clean_line(str(raw["value"]), 40)
            if raw.get("value") is not None
            else None,
            fingerprint=alert_fingerprint(labels),
        )

    @staticmethod
    def _groups_by_rule(rule_groups: list[dict[str, Any]]) -> dict[str, str]:
        found = {}
        for group in rule_groups:
            for rule in group.get("rules") or []:
                if rule.get("type", "alerting") == "alerting" and rule.get("name"):
                    found.setdefault(str(rule["name"]), str(group.get("name") or ""))
        return found

    async def alert_status(
        self, *, min_severity: str | None = None, include_pending: bool = True
    ) -> AlertStatus:
        now = self._clock()
        raw_alerts, alerts_fresh = await self._alerts()
        rule_groups, rules_fresh = await self._rule_groups()
        incidents = await self._open_incidents()
        groups = self._groups_by_rule(rule_groups)
        covering: dict[str, int] = {}
        for incident in incidents or []:
            for name in incident.alerts:
                covering.setdefault(name, incident.number)

        infos = [self._alert_info(raw, groups, now) for raw in raw_alerts]
        for info in infos:
            info.incident = covering.get(info.name)
        if min_severity is not None:
            limit = RANK[min_severity]
            infos = [i for i in infos if RANK.get(i.severity, len(RANK)) <= limit]
        order = lambda i: (RANK.get(i.severity, len(RANK)), i.name, i.fingerprint)  # noqa: E731
        firing = sorted((i for i in infos if i.state == "firing"), key=order)
        pending = sorted((i for i in infos if i.state == "pending"), key=order)
        by_severity: dict[str, int] = {}
        for info in firing:
            by_severity[info.severity] = by_severity.get(info.severity, 0) + 1

        problems = []
        rule_count = 0
        for group in rule_groups:
            for rule in group.get("rules") or []:
                if rule.get("type", "alerting") != "alerting":
                    continue
                rule_count += 1
                if rule.get("health") == "err":
                    problems.append(
                        RuleProblem(
                            group=str(group.get("name") or ""),
                            rule=str(rule.get("name") or ""),
                            health="err",
                            error=clean_line(str(rule.get("lastError") or ""), 300)
                            or None,
                        )
                    )
        fingerprints = sorted(i.fingerprint for i in firing)
        state_key = (
            hashlib.sha256(",".join(fingerprints).encode()).hexdigest()[:16]
            if fingerprints
            else "none"
        )
        freshness = combine([alerts_fresh] + ([rules_fresh] if rules_fresh else []))
        return AlertStatus(
            firing=firing,
            pending=pending if include_pending else [],
            firing_by_severity=by_severity,
            alert_rules=rule_count,
            rule_problems=problems,
            state_key=state_key,
            open_incidents=[i.number for i in incidents]
            if incidents is not None
            else None,
            freshness=_fresh(freshness, now),
            summary=self._alert_summary(
                firing, pending, problems, incidents, rule_count
            ),
        )

    @staticmethod
    def _alert_summary(
        firing: list[AlertInfo],
        pending: list[AlertInfo],
        problems: list[RuleProblem],
        incidents: list[Incident] | None,
        rule_count: int,
    ) -> str:
        if firing:
            parts = []
            for severity in SEVERITIES + ("unknown",):
                names = sorted({i.name for i in firing if i.severity == severity})
                if names:
                    parts.append(f"{severity}: {', '.join(names)}")
            text = f"{len(firing)} firing ({'; '.join(parts)})."
        else:
            text = "Nothing firing."
        if pending:
            text += f" {len(pending)} pending: {', '.join(sorted({i.name for i in pending}))}."
        if incidents is None:
            text += " Open incidents unknown (GitHub didn't answer)."
        elif incidents:
            text += (
                " Open incidents: "
                + ", ".join(f"#{i.number} ({', '.join(i.alerts)})" for i in incidents)
                + "."
            )
        uncovered = sorted(
            {i.name for i in firing if i.severity == "critical" and i.incident is None}
        )
        if uncovered and incidents is not None:
            text += f" No incident yet for critical: {', '.join(uncovered)}."
        if rule_count:
            text += f" {rule_count} alert rules loaded"
            text += (
                f"; {len(problems)} can't be evaluated."
                if problems
                else ", all healthy."
            )
        return text

    # ---- metrics ----------------------------------------------------------------

    async def query(
        self, expr: str, *, range_minutes: int | None = None, step_s: int | None = None
    ) -> MetricsResult:
        expr = expr.strip()
        now = self._clock()
        truncated = False
        if range_minutes is None:
            data, warnings = await self.prometheus.query(expr)
            kind, start, end, step = "instant", None, None, None
        else:
            span = range_minutes * 60
            wanted = step_s or max(MIN_STEP_S, math.ceil(span / DEFAULT_POINTS))
            step = max(wanted, MIN_STEP_S, math.ceil(span / MAX_POINTS))
            if step_s is not None and step > step_s:
                warnings_note = f"Step raised from {step_s} s to {step} s: at most {MAX_POINTS} points per series."
            else:
                warnings_note = None
            data, warnings = await self.prometheus.query_range(
                expr, start=now - span, end=now, step_s=step
            )
            if warnings_note:
                warnings = [warnings_note, *warnings]
            kind, start, end = "range", _iso(now - span), _iso(now)
        if not isinstance(data, dict):
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE, "Prometheus's answer had no result."
            )
        result_type = str(data.get("resultType") or "")
        result = data.get("result")
        series: list[Series] = []
        total = 0
        if result_type in ("vector", "matrix") and isinstance(result, list):
            total = len(result)
            truncated = total > MAX_SERIES
            for item in result[:MAX_SERIES]:
                labels = {
                    str(k): clean_line(str(v), MAX_LABEL_CHARS)
                    for k, v in sorted((item.get("metric") or {}).items())
                }
                if result_type == "vector":
                    value = item.get("value") or [None, None]
                    series.append(Series(labels=labels, value=_number(value[1])))
                else:
                    values = item.get("values") or []
                    if len(values) > MAX_POINTS:
                        truncated = True
                        values = values[-MAX_POINTS:]
                    series.append(
                        Series(
                            labels=labels,
                            points=[(float(t), _number(v)) for t, v in values],
                        )
                    )
        elif result_type in ("scalar", "string") and isinstance(result, list):
            total = 1
            series.append(Series(labels={}, value=_number(result[1])))
        return MetricsResult(
            query=expr,
            kind=kind,  # type: ignore[arg-type]
            result_type=result_type,
            start=start,
            end=end,
            step_s=step,
            series=series,
            series_total=total,
            truncated=truncated,
            warnings=warnings,
            summary=self._query_summary(
                kind, result_type, series, total, range_minutes, step
            ),
        )

    @staticmethod
    def _query_summary(
        kind: str,
        result_type: str,
        series: list[Series],
        total: int,
        range_minutes: int | None,
        step: int | None,
    ) -> str:
        if not total:
            return "No data: the query matched no series (check the metric and label names)."
        shown = f"{total} series" + (
            f", first {len(series)} shown" if total > len(series) else ""
        )
        if kind == "instant":
            samples = []
            for item in series[:3]:
                name = item.labels.get("__name__", "")
                rest = ",".join(
                    f'{k}="{v}"' for k, v in item.labels.items() if k != "__name__"
                )
                samples.append(f"{name}{{{rest}}} = {item.value}")
            return f"{shown} ({result_type}): " + "; ".join(samples)
        points = max((len(item.points or []) for item in series), default=0)
        return f"{shown} over {range_minutes} min, step {step} s, up to {points} points each."

    async def delivery(self, window: str) -> DeliveryMetrics:
        now = self._clock()
        days = 7 if window == "7d" else 30

        async def series() -> list[dict[str, Any]]:
            data, _ = await self.prometheus.query('{__name__=~"lmops_delivery_.+"}')
            return list((data or {}).get("result") or [])

        async def age() -> list[dict[str, Any]]:
            data, _ = await self.prometheus.query(
                'time() - node_textfile_mtime_seconds{file=~".*delivery.prom"}'
            )
            return list((data or {}).get("result") or [])

        (delivery_series, fresh), (age_series, _) = await asyncio.gather(
            self.cache.get("delivery", TTL["delivery"], series),
            self.cache.get("delivery_age", TTL["delivery"], age),
        )
        incidents_task = self._incidents_in_window(now - days * 86400)
        open_now = await self._open_incidents()
        window_incidents = await incidents_task

        def value(name: str, **labels: str) -> float | None:
            for item in delivery_series:
                metric = item.get("metric") or {}
                if metric.get("__name__") != name:
                    continue
                if all(metric.get(k) == v for k, v in labels.items()):
                    return _number((item.get("value") or [None, None])[1])
            return None

        def count(kind: str, status: str) -> int | None:
            found = value(
                "lmops_delivery_deployments", kind=kind, status=status, window=window
            )
            return int(found) if found is not None else None

        succeeded = count("deploy", "succeeded")
        reverted = count("deploy", "reverted")
        failed = count("deploy", "failed")
        rollbacks = count("rollback", "succeeded")
        total_lead = value("lmops_delivery_last_lead_time_seconds", part="total")
        last_lead = (
            LeadTime(
                total_s=total_lead,
                ci_s=value("lmops_delivery_last_lead_time_seconds", part="ci"),
                release_s=value(
                    "lmops_delivery_last_lead_time_seconds", part="release"
                ),
            )
            if total_lead is not None
            else None
        )
        lead_count = value("lmops_delivery_lead_time_deployments", window=window)
        running = value("lmops_delivery_deployment_running")
        data_age = (
            _number((age_series[0].get("value") or [None, None])[1])
            if age_series
            else None
        )

        opened = resolved = None
        restore: list[float] = []
        if window_incidents is not None:
            start = now - days * 86400
            opened = sum(
                1 for i in window_incidents if (parse_time(i.created_at) or 0) >= start
            )
            for incident in window_incidents:
                closed = parse_time(incident.closed_at)
                created = parse_time(incident.created_at)
                if not incident.open and closed and created and closed >= start:
                    restore.append(max(0.0, closed - created))
            resolved = len(restore)
        restore.sort()

        metrics = DeliveryMetrics(
            window=window,  # type: ignore[arg-type]
            deploys_succeeded=succeeded,
            deploys_reverted=reverted,
            deploys_failed=failed,
            rollbacks=rollbacks,
            deployment_frequency_per_week=round(succeeded * 7 / days, 2)
            if succeeded is not None
            else None,
            lead_time_p50_s=value(
                "lmops_delivery_lead_time_seconds", window=window, quantile="0.5"
            ),
            lead_time_p90_s=value(
                "lmops_delivery_lead_time_seconds", window=window, quantile="0.9"
            ),
            lead_time_deploys=int(lead_count) if lead_count is not None else None,
            last_lead_time=last_lead,
            change_failure_ratio=value(
                "lmops_delivery_change_failure_ratio", window=window
            ),
            deploy_time_to_restore_p50_s=value(
                "lmops_delivery_time_to_restore_seconds", window=window, quantile="0.5"
            ),
            deploy_time_to_restore_max_s=value(
                "lmops_delivery_time_to_restore_seconds", window=window, quantile="1"
            ),
            incidents_opened=opened,
            incidents_resolved=resolved,
            incident_time_to_restore_p50_s=restore[
                max(0, math.ceil(len(restore) / 2) - 1)
            ]
            if restore
            else None,
            incident_time_to_restore_max_s=restore[-1] if restore else None,
            open_incidents=len(open_now) if open_now is not None else None,
            deployment_running=bool(running) if running is not None else None,
            data_age_s=int(data_age) if data_age is not None else None,
            freshness=_fresh(fresh, now),
            summary="",
        )
        metrics.summary = self._delivery_summary(metrics, days)
        return metrics

    async def _incidents_in_window(self, start: float) -> list[Incident] | None:
        try:
            found, _ = await self.cache.get(
                f"incidents_since:{int(start // 3600)}",
                TTL["incidents"],
                lambda: self.incident_repo.recent(since_iso=_iso(start)),
            )
            return found
        except OpsError as err:
            logger.warning("Incidents unknown: %s", err.message)
            return None

    @staticmethod
    def _delivery_summary(m: DeliveryMetrics, days: int) -> str:
        if m.deploys_succeeded is None:
            text = (
                "No delivery metrics in Prometheus: is the metrics exporter running "
                "(docs/ops/pipeline-metrics.md)?"
            )
        else:
            reached = (m.deploys_succeeded or 0) + (m.deploys_reverted or 0)
            text = (
                f"Last {days} days: {m.deploys_succeeded} deploys "
                f"({m.deployment_frequency_per_week} a week)"
            )
            if m.lead_time_p50_s is not None:
                text += f", lead time median {duration(m.lead_time_p50_s)}"
            if m.change_failure_ratio is not None:
                failures = (m.deploys_reverted or 0) + (m.rollbacks or 0)
                text += (
                    f", change failure rate {round(m.change_failure_ratio * 100)}% "
                    f"({failures} of {reached})"
                )
            if m.deploy_time_to_restore_p50_s is not None:
                text += f", reverted deploys restored in {duration(m.deploy_time_to_restore_p50_s)} (median)"
            text += "."
        if m.incidents_resolved:
            text += (
                f" Incidents: {m.incidents_opened} opened, {m.incidents_resolved} resolved, "
                f"median {duration(m.incident_time_to_restore_p50_s)} to restore."
            )
        elif m.incidents_opened is not None:
            text += f" Incidents: {m.incidents_opened} opened, none resolved."
        if m.open_incidents:
            text += f" {m.open_incidents} open now."
        if m.data_age_s is not None and m.data_age_s > 900:
            text += f" The delivery data is {duration(m.data_age_s)} old (stale)."
        return text

    # ---- incidents -----------------------------------------------------------

    def _info(self, incident: Incident, now: float) -> IncidentInfo:
        opened = parse_time(incident.created_at)
        closed = parse_time(incident.closed_at)
        end = closed if (closed and not incident.open) else now
        return IncidentInfo(
            number=incident.number,
            url=incident.url,
            title=incident.title,
            state="open" if incident.open else "resolved",
            severity=incident.severity,
            alerts=list(incident.alerts),
            opened_at=incident.created_at,
            opened_by=incident.opened_by,
            resolved_at=incident.closed_at if not incident.open else None,
            duration_s=max(0, int(end - opened)) if opened else None,
        )

    async def incidents(
        self, *, number: int | None, state: str, limit: int
    ) -> IncidentList:
        now = self._clock()
        if number is not None:
            incident = await self.incident_repo.get(number)
            info = self._info(incident, now)
            entries = timeline(
                await self.incident_repo.comments(number),
                bot_login=self.settings.bot_login,
                approvers=self._approvers(),
            )
            info.entries = [IncidentEntry(**entry) for entry in entries]
            return IncidentList(
                incidents=[info],
                freshness=_fresh(Freshness("live", now), now),
                summary=f"Incident #{number} is {info.state}: {', '.join(info.alerts)}, "
                f"{info.severity}, {len(info.entries)} timeline entries.",
            )
        if state == "open":
            found, fresh = await self.cache.get(
                "incidents_open", TTL["incidents"], self.incident_repo.open_incidents
            )
        else:
            start = now - 90 * 86400
            found, fresh = await self.cache.get(
                f"incidents_since:{int(start // 3600)}",
                TTL["incidents"],
                lambda: self.incident_repo.recent(since_iso=_iso(start)),
            )
            if state == "resolved":
                found = [i for i in found if not i.open]
        infos = [self._info(i, now) for i in found][:limit]
        if not infos:
            summary = {
                "open": "No open incidents.",
                "resolved": "No resolved incidents in the last 90 days.",
            }.get(state, "No incidents in the last 90 days.")
        else:
            label = {"open": "open ", "resolved": "resolved "}.get(state, "")
            summary = f"{len(infos)} {label}incident(s): " + "; ".join(
                f"#{i.number} {i.state} ({', '.join(i.alerts)}, {duration(i.duration_s)})"
                for i in infos
            )
        return IncidentList(
            incidents=infos, freshness=_fresh(fresh, now), summary=summary
        )

    @asynccontextmanager
    async def _incident_lock(self) -> AsyncIterator[None]:
        """One incident change at a time, across processes (the ops store's lock)."""
        if self.store is None:
            async with self._local_lock:
                yield
            return
        try:
            async with self.store.transaction() as cur:
                await cur.execute("SELECT pg_advisory_xact_lock(%s)", (INCIDENT_LOCK,))
                yield
        except StoreError as err:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"The ops store isn't usable, so no incident was changed ({err}).",
            ) from err

    async def _firing(self) -> dict[str, list[dict[str, Any]]]:
        """Prometheus's alerts right now, firing ones by name (never from the cache)."""
        raw = await self.prometheus.alerts()
        self.cache.put("alerts", raw)
        firing: dict[str, list[dict[str, Any]]] = {}
        for alert in raw:
            name = str((alert.get("labels") or {}).get("alertname") or "")
            if alert.get("state") == "firing" and name:
                firing.setdefault(name, []).append(alert)
        return firing

    @staticmethod
    def _active(raw: list[dict[str, Any]], names: Sequence[str]) -> dict[str, str]:
        """Of `names`, those Prometheus reports active, with their state."""
        found: dict[str, str] = {}
        for alert in raw:
            name = str((alert.get("labels") or {}).get("alertname") or "")
            if name in names:
                state = "firing" if alert.get("state") == "firing" else "pending"
                if found.get(name) != "firing":
                    found[name] = state
        return found

    async def create_incident(
        self, *, alerts: Sequence[str], summary: str, actor: str, cid: str | None
    ) -> IncidentResult:
        names = list(dict.fromkeys(alerts))
        async with self._incident_lock():
            firing = await self._firing()
            missing = [name for name in names if name not in firing]
            if missing:
                raise OpsError(
                    ErrorCode.CONFLICT,
                    f"No incident opened: Prometheus doesn't report "
                    f"{', '.join(missing)} as firing right now.",
                    remediation="An incident opens only for alerts Prometheus reports as "
                    "firing (pending alerts must wait out their `for`). Check "
                    "check_alert_status.",
                    context={"not_firing": missing},
                )
            severity_of = {
                name: min(
                    (
                        str((a.get("labels") or {}).get("severity") or "unknown")
                        for a in firing[name]
                    ),
                    key=lambda s: RANK.get(s, len(RANK)),
                )
                for name in names
            }
            too_low = [n for n in names if severity_of[n] not in INCIDENT_SEVERITIES]
            if too_low:
                raise OpsError(
                    ErrorCode.CONFLICT,
                    f"No incident opened: {', '.join(too_low)} "
                    f"({', '.join(severity_of[n] for n in too_low)}) can't open one. Only "
                    "critical and high alerts open incidents.",
                    remediation="Medium alerts go in the daily digest and low ones stay on "
                    "the dashboard (monitoring://routing).",
                    context={"severity": severity_of},
                )
            open_now = await self.incident_repo.open_incidents()
            self.cache.put("incidents_open", open_now)
            covering = [i for i in open_now if set(i.alerts) & set(names)]
            if covering:
                return await self._extend(covering[0], names, firing, actor)
            ordered = sorted(
                names, key=lambda n: (RANK.get(severity_of[n], 9), names.index(n))
            )
            severity = severity_of[ordered[0]]
            rule_groups, _ = await self._rule_groups()
            title, body = self._incident_text(
                ordered,
                firing,
                severity,
                summary,
                actor,
                cid,
                groups=self._groups_by_rule(rule_groups),
            )
            incident = await self.incident_repo.create(
                title=title, body=body, severity=severity
            )
            self.cache.invalidate("incidents_open")
        event = await self._publish_opened(incident)
        return IncidentResult(
            number=incident.number,
            url=incident.url,
            performed=True,
            created=True,
            state="open",
            severity=severity,
            alerts=list(incident.alerts),
            message=f"Opened incident #{incident.number} for {', '.join(incident.alerts)} "
            f"({severity}).{event}",
        )

    async def _extend(
        self,
        incident: Incident,
        names: Sequence[str],
        firing: dict[str, list[dict[str, Any]]],
        actor: str,
    ) -> IncidentResult:
        new = [n for n in names if n not in incident.alerts]
        if not new:
            return IncidentResult(
                number=incident.number,
                url=incident.url,
                performed=False,
                created=False,
                state="open",
                severity=incident.severity,
                alerts=list(incident.alerts),
                message=f"Incident #{incident.number} already covers {', '.join(names)}.",
            )
        updated = await self.incident_repo.rewrite_marker(
            incident, list(incident.alerts) + new
        )
        lines = [
            entry_marker("alerts", actor),
            f"**{_hhmm(self._clock())} · alerts** · {_code(actor)} (checked by the "
            "lm-ops monitoring server)",
            "",
            "Also firing now, and added to this incident:",
            "",
        ]
        for name in new:
            alert = firing[name][0]
            annotations = alert.get("annotations") or {}
            severity = (alert.get("labels") or {}).get("severity") or "unknown"
            lines.append(
                f"- {_code(name)} ({severity}): "
                + _prose(clean_line(str(annotations.get("summary") or name), 300), 300)
            )
        await self.incident_repo.comment(incident.number, "\n".join(lines) + "\n")
        self.cache.invalidate("incidents_open")
        return IncidentResult(
            number=updated.number,
            url=updated.url,
            performed=True,
            created=False,
            state="open",
            severity=updated.severity,
            alerts=list(updated.alerts),
            message=f"Added {', '.join(new)} to open incident #{updated.number}.",
        )

    def _incident_text(
        self,
        names: Sequence[str],
        firing: dict[str, list[dict[str, Any]]],
        severity: str,
        summary: str,
        actor: str,
        cid: str | None,
        *,
        groups: dict[str, str],
    ) -> tuple[str, str]:
        first = firing[names[0]][0]
        headline = clean_line(
            str((first.get("annotations") or {}).get("summary") or names[0]), 100
        )
        more = f" (+{len(names) - 1} more)" if len(names) > 1 else ""
        title = f"[{severity}] {headline}{more}"
        now = self._clock()
        rows = [
            "| Alert | Severity | Firing since | Runbook |",
            "|---|---|---|---|",
        ]
        details = []
        for name in names:
            alert = firing[name][0]
            labels = alert.get("labels") or {}
            annotations = alert.get("annotations") or {}
            since = parse_time(alert.get("activeAt"))
            when = (
                f"{_hhmm(since)} ({duration(now - since)} ago)" if since else "unknown"
            )
            runbook = annotations.get("runbook")
            rows.append(
                f"| {_code(name)} | {labels.get('severity') or 'unknown'} | {when} | "
                f"{_code(str(runbook)) if runbook else 'none yet'} |"
            )
            text = clean_line(str(annotations.get("summary") or ""), 300)
            if text and text[-1] not in ".!?":
                text += "."
            more_text = clean_line(str(annotations.get("description") or ""), 600)
            details.append(
                f"- **{_code(name)}**: " + _prose(f"{text} {more_text}".strip(), 900)
            )
        cleaned, _ = redact(summary.strip())
        dashboards = sorted(
            {
                f"{self.settings.grafana_url}/d/{DASHBOARDS[group]}"
                for group in {groups.get(n) for n in names}
                if group in DASHBOARDS
            }
        ) or [f"{self.settings.grafana_url}/d/lm-ops-staging"]
        body = "\n".join(
            [
                marker(names, severity, actor),
                "## Alerts",
                "",
                *rows,
                "",
                *details,
                "",
                "## The monitoring agent's summary",
                "",
                "<details><summary>Written by "
                f"{_code(actor)} (AI-assisted; not checked by the server)</summary>",
                "",
                _prose(cleaned, 1500) or "_No summary given._",
                "",
                "</details>",
                "",
                "## Where to look (on the laptop)",
                "",
                f"- Prometheus alerts: {self.settings.prometheus_url}/alerts",
                *[f"- Grafana: {url}" for url in dashboards],
                "",
                f"Opened {_hhmm(now)} by {_code(actor)} through the lm-ops `monitoring` "
                "server, after Prometheus reported every alert above as firing"
                + (f" (correlation {_code(cid)})" if cid else "")
                + ". The timeline is in the comments: only entries by "
                f"{_code(self.settings.bot_login)} and by the approvers count.",
            ]
        )
        return title, body + "\n"

    async def _publish_opened(self, incident: Incident) -> str:
        """Queue incident_opened for the incident agent (item 13); best effort."""
        if self.store is None:
            return ""
        from ops.events.model import SERVER_MONITORING, NewEvent
        from ops.events.queue import PublishRefused, enqueue

        try:
            event_id, _ = await enqueue(
                self.store,
                NewEvent(
                    "incident_opened",
                    f"incident:{incident.number}",
                    SERVER_MONITORING,
                    {
                        "incident": incident.number,
                        "alerts": list(incident.alerts),
                        "severity": incident.severity,
                    },
                ),
            )
        except (StoreError, PublishRefused) as err:
            logger.warning("incident_opened not queued: %s", err)
            return " The incident_opened event couldn't be queued."
        return f" Queued event #{event_id} (incident_opened)."

    async def update_incident(
        self, *, number: int, kind: str, text: str, actor: str
    ) -> IncidentResult:
        async with self._incident_lock():
            incident = await self.incident_repo.get(number)
            if not incident.open:
                raise OpsError(
                    ErrorCode.CONFLICT,
                    f"Incident #{number} is resolved: its record is closed.",
                    remediation="A new outage gets a new incident (create_incident).",
                )
            cleaned, _ = redact(text.strip())
            body = "\n".join(
                [
                    entry_marker(kind, actor),
                    f"**{_hhmm(self._clock())} · {kind}** · {_code(actor)} (agent-written, "
                    "through the lm-ops monitoring server)",
                    "",
                    _prose(cleaned, 1500),
                ]
            )
            comment = await self.incident_repo.comment(number, body + "\n")
        queued = await self._publish_updated(incident, kind, actor, comment.get("id"))
        if kind == "escalation":
            queued += await self._push_escalation(incident, cleaned, actor, comment)
        return IncidentResult(
            number=incident.number,
            url=incident.url,
            performed=True,
            created=False,
            state="open",
            severity=incident.severity,
            alerts=list(incident.alerts),
            message=f"Added a {kind} entry to incident #{number}.{queued}",
        )

    async def _push_escalation(
        self, incident: Incident, text: str, actor: str, comment: dict[str, Any]
    ) -> str:
        """An escalation entry reaches Christopher's phone (item 13a): the
        incident agent hands over, so a person must hear of it. Best effort:
        the entry is in the timeline either way."""
        try:
            sent = await self.send_alert(
                severity=incident.severity,
                kind="escalation",
                title=f"Incident #{incident.number} needs you",
                message=text,
                key=f"escalation:{incident.number}:{comment.get('id')}",
                incident=incident.number,
                link=None,
                actor=actor,
                cid=None,
            )
        except OpsError as err:
            logger.warning("escalation push failed: %s", err.message)
            return " The push to Christopher failed; the entry is in the timeline."
        return " Christopher got a push." if sent.sent else ""

    async def _publish_updated(
        self, incident: Incident, kind: str, actor: str, comment_id: Any
    ) -> str:
        """Queue incident_updated for the incident agent (item 13a, D71), unless
        the entry is its own: it mustn't wake itself. Best effort."""
        if self.store is None or not isinstance(comment_id, int):
            return ""
        if self._policy is not None and self._policy().role_of(actor) == "incident":
            return ""
        from ops.events.model import SERVER_MONITORING, NewEvent
        from ops.events.queue import PublishRefused, enqueue

        try:
            event_id, _ = await enqueue(
                self.store,
                NewEvent(
                    "incident_updated",
                    f"incident:{incident.number}:entry:{comment_id}",
                    SERVER_MONITORING,
                    {
                        "incident": incident.number,
                        "kind": kind,
                        "by": actor,
                        "alerts": list(incident.alerts),
                    },
                ),
            )
        except (StoreError, PublishRefused) as err:
            logger.warning("incident_updated not queued: %s", err)
            return " The incident_updated event couldn't be queued."
        return f" Queued event #{event_id} (incident_updated)."

    async def resolve_incident(
        self, *, number: int, summary: str, actor: str
    ) -> IncidentResult:
        async with self._incident_lock():
            incident = await self.incident_repo.get(number)
            if not incident.open:
                return IncidentResult(
                    number=incident.number,
                    url=incident.url,
                    performed=False,
                    created=False,
                    state="resolved",
                    severity=incident.severity,
                    alerts=list(incident.alerts),
                    message=f"Incident #{number} was already resolved.",
                )
            raw = await self.prometheus.alerts()
            self.cache.put("alerts", raw)
            active = self._active(raw, incident.alerts)
            if active:
                states = ", ".join(
                    f"{name} ({state})" for name, state in sorted(active.items())
                )
                raise OpsError(
                    ErrorCode.CONFLICT,
                    f"Incident #{number} stays open: Prometheus still reports {states}.",
                    remediation="Resolve it once none of its alerts is firing or pending "
                    "(check_alert_status).",
                    context={"active": active},
                )
            now = self._clock()
            opened = parse_time(incident.created_at)
            took = duration(now - opened) if opened else "unknown time"
            cleaned, _ = redact(summary.strip())
            body = "\n".join(
                [
                    entry_marker("resolution", actor),
                    f"**Resolved {_hhmm(now)}** by {_code(actor)} after {took}. Prometheus "
                    "reports none of this incident's alerts as firing or pending.",
                    "",
                    _prose(cleaned, 3000),
                ]
            )
            await self.incident_repo.comment(number, body + "\n")
            closed = await self.incident_repo.close(number)
            self.cache.invalidate("incidents_open")
        return IncidentResult(
            number=closed.number,
            url=closed.url,
            performed=True,
            created=False,
            state="resolved",
            severity=closed.severity,
            alerts=list(closed.alerts),
            message=f"Resolved incident #{number} after {took}.",
        )

    # ---- notifications ------------------------------------------------------------

    def allowed_link(self, link: str) -> bool:
        owner_repo = self.settings.repo
        prefixes = (
            f"https://github.com/{owner_repo}/",
            f"https://github.com/{self.settings.incidents_repo}/",
            f"{self.settings.grafana_url}/",
            f"{self.settings.prometheus_url}/",
        )
        return any(
            link.startswith(prefix) for prefix in prefixes
        ) and not _CONTROL.search(link)

    def _clean_message(self, message: str) -> str:
        text = _CONTROL.sub(" ", message.replace("\r\n", "\n"))
        text, _ = redact(text)
        text = _URL.sub(
            lambda m: m.group(0) if self.allowed_link(m.group(0)) else "[link removed]",
            text,
        )
        lines = [" ".join(line.split()) for line in text.strip().split("\n")]
        text = "\n".join(lines)
        while "\n\n\n" in text:
            text = text.replace("\n\n\n", "\n\n")
        return text[:1000]

    async def send_alert(
        self,
        *,
        severity: str,
        kind: str,
        title: str,
        message: str,
        key: str | None,
        incident: int | None,
        link: str | None,
        actor: str,
        cid: str | None,
        dedupe_minutes: int | None = None,
    ) -> NotificationResult:
        if self.store is None:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "Notifications need the ops store (it remembers what was sent).",
            )
        heading = KIND_TITLE.get(kind, severity.capitalize())
        full_title = clean_line(f"{heading}: {clean_line(title, 120)}", 140)
        text = self._clean_message(message)
        click = None
        if incident is not None:
            found = await self.incident_repo.get(incident)
            click = found.url
            text = (text + f"\n\nIncident #{found.number} ({found.severity}).").strip()
        elif link is not None:
            if not self.allowed_link(link):
                raise OpsError(
                    ErrorCode.INVALID_INPUT,
                    "That link isn't allowed in a notification.",
                    remediation="Link to the loan-manager or incidents repository on GitHub, "
                    "or to Grafana or Prometheus on this machine.",
                )
            click = link
        priority = PRIORITY[severity]
        if kind == "resolved":
            priority = min(priority, 3)
        elif kind == "test":
            priority = 3  # a setup test should be heard (priority 2 shows no pop-up)
        elif kind == "digest":
            priority = 3
        elif kind in ("approval", "escalation"):
            priority = max(priority, 4)
        tags = [KIND_TAG.get(kind, SEVERITY_TAG[severity]), severity, "lm-ops"]
        dedupe_key = key or (
            f"{kind}:{severity}:"
            + hashlib.sha256(full_title.lower().encode()).hexdigest()[:16]
        )
        minutes = dedupe_minutes or self.settings.dedupe_minutes
        try:
            async with self.store.transaction() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"notify:{dedupe_key}",),
                )
                await cur.execute(
                    "SELECT sent_at FROM notifications WHERE key = %s"
                    " AND sent_at > now() - make_interval(mins => %s)"
                    " ORDER BY sent_at DESC LIMIT 1",
                    (dedupe_key, minutes),
                )
                row = await cur.fetchone()
                if row is not None:
                    previous = row["sent_at"].astimezone(timezone.utc)
                    return NotificationResult(
                        sent=False,
                        key=dedupe_key,
                        kind=kind,
                        severity=severity,
                        priority=priority,
                        title=full_title,
                        message_id=None,
                        sent_at=None,
                        previous_at=_iso(previous.timestamp()),
                        message=f"Not sent: the same notification went out at "
                        f"{previous:%Y-%m-%d %H:%M} UTC (one per key every {minutes} min).",
                    )
                answer = await self.ntfy.publish(
                    title=full_title,
                    message=text or full_title,
                    priority=priority,
                    tags=tags,
                    click=click,
                )
                message_id = str(answer.get("id") or "")[:40] or None
                await cur.execute(
                    "INSERT INTO notifications"
                    " (key, kind, severity, title, priority, message_id, sent_by, correlation_id)"
                    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING sent_at",
                    (
                        dedupe_key,
                        kind,
                        severity,
                        full_title,
                        priority,
                        message_id,
                        actor,
                        cid,
                    ),
                )
                sent = await cur.fetchone()
        except StoreError as err:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"The ops store isn't usable ({err}); if a notification went out, it "
                "wasn't recorded.",
            ) from err
        sent_at = sent["sent_at"].timestamp() if sent else self._clock()
        return NotificationResult(
            sent=True,
            key=dedupe_key,
            kind=kind,
            severity=severity,
            priority=priority,
            title=full_title,
            message_id=message_id,
            sent_at=_iso(sent_at),
            previous_at=None,
            message=f"Sent to ntfy at priority {priority}"
            + (" with a link to the incident." if incident is not None else "."),
        )

    async def notifications(
        self,
        *,
        since_hours: int,
        kind: str | None,
        key_prefix: str | None,
        limit: int,
    ) -> NotificationList:
        """What was sent (the ops store's record), newest first."""
        if self.store is None:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "The record of notifications is in the ops store, which isn't set up.",
            )
        try:
            async with self.store.transaction() as cur:
                # One fixed statement: an unused filter is NULL.
                await cur.execute(
                    "SELECT key, kind, severity, title, priority, sent_by, sent_at"
                    " FROM notifications"
                    " WHERE sent_at > now() - make_interval(hours => %s)"
                    " AND (%s::text IS NULL OR kind = %s)"
                    " AND (%s::text IS NULL OR starts_with(key, %s))"
                    " ORDER BY sent_at DESC, id DESC LIMIT %s",
                    (since_hours, kind, kind, key_prefix, key_prefix, limit),
                )
                rows = await cur.fetchall()
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err
        records = [
            NotificationRecord(
                key=row["key"],
                kind=row["kind"],
                severity=row["severity"],
                title=row["title"],
                priority=row["priority"],
                sent_by=row["sent_by"],
                sent_at=_iso(row["sent_at"].timestamp()),
            )
            for row in rows
        ]
        by_kind: dict[str, int] = {}
        for record in records:
            by_kind[record.kind] = by_kind.get(record.kind, 0) + 1
        summary = (
            f"{len(records)} notification(s) in the last {since_hours} h"
            + (f" (the newest {limit})" if len(records) == limit else "")
            + ": "
            + ", ".join(f"{n} {k}" for k, n in sorted(by_kind.items()))
            + "."
            if records
            else f"No notifications in the last {since_hours} h."
        )
        return NotificationList(notifications=records, summary=summary)

    def _audit_files(self, since: float) -> list[Any]:
        """Current audit files, plus yesterday's archives if the window reaches back."""
        directory = self.settings.audit_dir
        if not directory.is_dir():
            return []
        files = sorted(directory.glob("*.jsonl"))
        today = datetime.fromtimestamp(self._clock(), timezone.utc).date()
        if datetime.fromtimestamp(since, timezone.utc).date() < today:
            yesterday = (today - timedelta(days=1)).isoformat()
            files += sorted(directory.glob(f"*-{yesterday}*.jsonl.gz"))
        return files

    async def security_alerts(self, *, since_minutes: int) -> SecurityAlertList:
        """The audit logs' security_alert lines (bursts of refusals, rejected keys, calls over the limit)."""
        now = self._clock()
        since = now - since_minutes * 60

        def read() -> tuple[list[SecurityAlert], int]:
            found: list[SecurityAlert] = []
            files = self._audit_files(since)
            for path in files:
                opener = gzip.open if path.suffix == ".gz" else open
                try:
                    with opener(
                        path, "rt", encoding="utf-8", errors="replace"
                    ) as handle:
                        for line in handle:
                            if '"security_alert"' not in line:
                                continue
                            try:
                                record = json.loads(line)
                            except ValueError:
                                continue
                            at = parse_time(record.get("ts"))
                            if record.get("event") != "security_alert" or not at:
                                continue
                            if at < since:
                                continue
                            server = clean_line(str(record.get("server") or "?"), 40)
                            found.append(
                                SecurityAlert(
                                    at=_iso(at),
                                    server=server,
                                    alert=clean_line(
                                        str(record.get("alert") or "?"), 40
                                    ),
                                    identity=clean_line(
                                        str(record.get("identity") or "unknown"), 64
                                    ),
                                    count=int(record.get("count") or 0),
                                    window_s=int(record.get("window_s") or 0),
                                    key=f"{server}:{record.get('ts')}"[:120],
                                )
                            )
                except OSError as err:
                    logger.warning("Audit file %s unreadable: %s", path, err)
            return found, len(files)

        alerts, files_read = await asyncio.to_thread(read)
        alerts.sort(key=lambda a: a.at, reverse=True)
        alerts = alerts[:50]
        summary = (
            f"{len(alerts)} security alert(s) in the last {since_minutes} min: "
            + "; ".join(
                f"{a.alert} by {a.identity} on {a.server} ({a.count} in {a.window_s} s)"
                for a in alerts[:5]
            )
            + "."
            if alerts
            else f"No security alerts in the last {since_minutes} min "
            f"({files_read} audit file(s) read)."
        )
        return SecurityAlertList(alerts=alerts, files_read=files_read, summary=summary)
