"""The metrics exporter: CI, delivery and repository metrics for Prometheus
(items 11b and 14b).

The dispatcher starts it every 5 minutes (LM_OPS_EVENTS_EXPORT_EVERY_S). Like
the poller, it is an MCP client with its own read-only identity,
`metrics-exporter`, and holds no GitHub credential: it asks the `cicd` server
for CI statistics (get_ci_metrics) and the `git` server for repository health
(get_repo_health), reads the deploy history from the ops store, and writes
three files in Prometheus's text format:

    ~/.local/state/lm-ops/metrics/ci.prom        success ratios, run and queue
                                                 times, whether master is red
    ~/.local/state/lm-ops/metrics/delivery.prom  deployments, change failure
                                                 rate, lead time, time to restore
    ~/.local/state/lm-ops/metrics/repo.prom      open and flagged pull requests,
                                                 merges, branches that can go,
                                                 releases (item 14b)

node_exporter's textfile collector (container lmops-ops-metrics) serves them
to Prometheus (design D53). Each file is replaced in one step. A file the
exporter couldn't refresh keeps its old contents, and its age raises
OpsMetricsStale; it isn't refreshed from data the cicd server marks stale
either, so an outage at GitHub shows instead of hiding behind old numbers.

    python -m ops.metrics.exporter --env-file ~/.config/lm-ops/metrics-exporter.env
    python -m ops.metrics.exporter --env-file ... --check   (everything but writing)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx2

from ops.agents.config import AgentSettings, load_agent_settings
from ops.agents.mcp import McpSession, SessionError, correlation_id
from ops.common import deployments
from ops.common.deployments import Deployment
from ops.common.keys import read_key_file
from ops.common.settings import ConfigError, load_env, raise_problems
from ops.common.store import Store, StoreError, store_settings
from ops.metrics.textfile import Metric, render, write_atomic

DEFAULT_DIR = "~/.local/state/lm-ops/metrics"
CI_FILE = "ci.prom"
DELIVERY_FILE = "delivery.prom"
REPO_FILE = "repo.prom"
DELIVERY_DAYS = 30
WINDOWS = {"7d": 7, "30d": 30}
KINDS = ("deploy", "rollback")
ENDED = ("succeeded", "reverted", "failed")
_WORKFLOW = re.compile(r"^[A-Za-z0-9._-]{1,100}\.ya?ml$")


def _ts(value: str | None) -> float | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _quantile(values: Sequence[float], q: float) -> float | None:
    """Nearest rank, as get_ci_metrics computes its quantiles."""
    if not values:
        return None
    ordered = sorted(values)
    return round(float(ordered[max(0, math.ceil(q * len(ordered)) - 1)]), 1)


# ---- ci.prom -----------------------------------------------------------------


def ci_metrics(data: dict[str, Any]) -> list[Metric]:
    """Gauges from get_ci_metrics' answer (design D52: computed over fixed
    windows from GitHub's history, so the laptop sleeping loses nothing)."""
    workflow = str(data["workflow"])
    runs = Metric(
        "lmops_ci_runs",
        "Finished CI attempts in the window, by result. Every attempt of a rerun "
        "counts; test/ branches are left out.",
    )
    ratio = Metric(
        "lmops_ci_success_ratio", "Passed attempts / (passed + failed) in the window"
    )
    duration = Metric(
        "lmops_ci_run_duration_seconds",
        "Run time of the window's finished attempts (nearest-rank quantiles)",
    )
    for window in data["windows"]:
        labels = {
            "workflow": workflow,
            "branch": str(window["branch"]),
            "window": str(window["window"]),
        }
        runs.add(window["succeeded"], **labels, result="success")
        runs.add(window["failed"], **labels, result="failure")
        runs.add(window["cancelled"], **labels, result="cancelled")
        ratio.add(window["success_ratio"], **labels)
        duration.add(window["duration_p50_s"], **labels, quantile="0.5")
        duration.add(window["duration_p95_s"], **labels, quantile="0.95")

    queue = data["queue"]
    queue_labels = {"workflow": workflow, "window": str(queue["window"])}
    waited = Metric(
        "lmops_ci_job_queue_seconds",
        "How long jobs waited for a runner, in the window's newest runs",
    )
    waited.add(queue["p50_s"], **queue_labels, quantile="0.5")
    waited.add(queue["p95_s"], **queue_labels, quantile="0.95")
    queued_jobs = Metric(
        "lmops_ci_queue_jobs", "How many jobs the queue times come from"
    )
    queued_jobs.add(queue["jobs"], **queue_labels)

    job_runs = Metric(
        "lmops_ci_job_runs",
        "Finished jobs in the newest runs of the last 7 days, by job and result",
    )
    job_time = Metric(
        "lmops_ci_job_duration_seconds",
        "Job run time in the newest runs of the last 7 days",
    )
    for job in data["jobs"]:
        # Not "job": Prometheus sets that label to the scrape job (ops-metrics)
        # and would rename this one exported_job.
        labels = {"workflow": workflow, "ci_job": str(job["name"]), "window": "7d"}
        job_runs.add(job["succeeded"], **labels, result="success")
        job_runs.add(job["failed"], **labels, result="failure")
        job_time.add(job["duration_p50_s"], **labels, quantile="0.5")
        job_time.add(job["duration_p95_s"], **labels, quantile="0.95")

    master = data["master"]
    red = Metric(
        "lmops_ci_master_red",
        "1 when the newest finished run on master failed, 0 when it passed",
    )
    red.add(None if master["red"] is None else int(master["red"]), workflow=workflow)
    red_since = Metric(
        "lmops_ci_master_red_since_timestamp_seconds",
        "When master turned red (Unix time), only while it is red",
    )
    if master["red"]:
        red_since.add(_ts(master["red_since"]), workflow=workflow)
    last_green = Metric(
        "lmops_ci_master_last_success_timestamp_seconds",
        "When a run on master last passed (Unix time)",
    )
    last_green.add(_ts(master["last_success_at"]), workflow=workflow)
    excluded = Metric(
        "lmops_ci_runs_excluded",
        "Runs on test/ branches in the last 14 days, left out of every count",
    )
    excluded.add(data["excluded_runs"], workflow=workflow)
    truncated = Metric(
        "lmops_ci_history_truncated",
        "1 when GitHub had more runs than were read: the counts are partial",
    )
    truncated.add(int(bool(data["truncated"])), workflow=workflow)
    return [
        runs,
        ratio,
        duration,
        waited,
        queued_jobs,
        job_runs,
        job_time,
        red,
        red_since,
        last_green,
        excluded,
        truncated,
    ]


# ---- repo.prom (item 14b) --------------------------------------------------------


def repo_metrics(data: dict[str, Any]) -> list[Metric]:
    """Gauges from get_repo_health's answer (design D86)."""
    open_prs = Metric(
        "lmops_repo_open_pull_requests", "Open pull requests, ready or draft"
    )
    open_prs.add(int(data["open_count"]) - int(data["draft_count"]), state="ready")
    open_prs.add(data["draft_count"], state="draft")
    flagged = Metric(
        "lmops_repo_flagged_pull_requests",
        "Open pull requests with the ai-flagged label (merging blocked)",
    )
    flagged.add(len(data["flagged"]))
    conflicting = Metric(
        "lmops_repo_conflicting_pull_requests",
        "Open pull requests GitHub can't merge cleanly",
    )
    conflicting.add(len(data["conflicting"]))
    oldest = Metric(
        "lmops_repo_oldest_open_pull_request_age_seconds",
        "Age of the oldest open pull request, while there is one",
    )
    oldest.add(data["oldest_open_age_s"])
    merged = Metric(
        "lmops_repo_merged_pull_requests",
        "Pull requests merged in the window (prev_7d: the 7 days before the last 7)",
    )
    for window, field_name in (
        ("7d", "merged_7d"),
        ("prev_7d", "merged_prev_7d"),
        ("30d", "merged_30d"),
    ):
        merged.add(data[field_name], window=window)
    to_merge = Metric(
        "lmops_repo_time_to_merge_seconds",
        "From opening to merge, pull requests merged in the last 30 days "
        "(nearest-rank quantiles)",
    )
    to_merge.add(data["time_to_merge_s"].get("p50"), quantile="0.5", window="30d")
    to_merge.add(data["time_to_merge_s"].get("p90"), quantile="0.9", window="30d")
    commits = Metric("lmops_repo_master_commits", "Commits on master in the window")
    commits.add(data["master_commits_7d"], window="7d")
    branches = Metric("lmops_repo_branches", "Branches in the repository")
    branches.add(data["branches"])
    stale = Metric(
        "lmops_repo_stale_branches",
        "Branches that can go: merged, demo (test/), or quiet with unmerged work",
    )
    for kind in ("merged", "demo", "quiet"):
        stale.add(data["stale"].get(kind, 0), kind=kind)
    tags = Metric("lmops_repo_release_tags", "staging- release tags")
    tags.add(data["release_tags"])
    last_release = Metric(
        "lmops_repo_last_release_timestamp_seconds",
        "When the newest release tag was made (Unix time)",
    )
    last_release.add(_ts(data["last_release_at"]))
    since_release = Metric(
        "lmops_repo_commits_since_release",
        "Commits on master after the newest release tag",
    )
    since_release.add(data["commits_since_release"])
    return [
        open_prs,
        flagged,
        conflicting,
        oldest,
        merged,
        to_merge,
        commits,
        branches,
        stale,
        tags,
        last_release,
        since_release,
    ]


# ---- delivery.prom -------------------------------------------------------------


def _step_end(deployment: Deployment, name: str) -> float | None:
    for step in deployment.steps:
        if step.get("name") == name and step.get("finished_at"):
            return _ts(str(step["finished_at"]))
    return None


def delivery_metrics(
    history: Sequence[Deployment],
    master_runs: Sequence[dict[str, Any]] | None,
    now: float,
) -> list[Metric]:
    """Delivery metrics from the deploy history (design D55).

    Lead time needs master's CI runs (commit and CI times); without them
    (cicd unreachable) its series are left out and the rest is still written.
    """
    ended = [d for d in history if d.status in ENDED and d.finished_at is not None]

    committed: dict[str, float] = {}  # sha -> when it was committed
    ci_passed: dict[str, float] = {}  # sha -> when CI on master first passed
    for run in master_runs or []:
        sha = str(run["sha"])
        at = _ts(run.get("committed_at")) or _ts(run.get("created_at"))
        if at is not None:
            committed[sha] = min(committed.get(sha, at), at)
        end = _ts(run.get("finished_at"))
        if run.get("conclusion") == "success" and end is not None:
            ci_passed[sha] = min(ci_passed.get(sha, end), end)

    counts = Metric(
        "lmops_delivery_deployments",
        "Staging deployments that ended in the window, by kind and result",
    )
    failure_ratio = Metric(
        "lmops_delivery_change_failure_ratio",
        "(Reverted deploys + rollbacks) / deploys that reached staging, in the window",
    )
    lead = Metric(
        "lmops_delivery_lead_time_seconds",
        "From commit to running on staging, for the window's successful deploys",
    )
    lead_count = Metric(
        "lmops_delivery_lead_time_deployments",
        "How many deploys the lead times come from",
    )
    restore = Metric(
        "lmops_delivery_time_to_restore_seconds",
        "How long a reverted deploy's version ran before the previous one was back",
    )
    for window, days in WINDOWS.items():
        inside = [d for d in ended if d.finished_at.timestamp() >= now - days * 86400]  # type: ignore[union-attr]

        def number(kind: str, status: str) -> int:
            return sum(1 for d in inside if d.kind == kind and d.status == status)

        for kind in KINDS:
            for status in ENDED:
                counts.add(
                    number(kind, status), kind=kind, status=status, window=window
                )
        changes = number("deploy", "succeeded") + number("deploy", "reverted")
        failures = number("deploy", "reverted") + number("rollback", "succeeded")
        failure_ratio.add(
            min(1.0, failures / changes) if changes else None, window=window
        )

        if master_runs is not None:
            times = [
                max(0.0, d.finished_at.timestamp() - committed[d.sha])  # type: ignore[union-attr]
                for d in inside
                if d.kind == "deploy" and d.status == "succeeded" and d.sha in committed
            ]
            lead_count.add(len(times), window=window)
            lead.add(_quantile(times, 0.5), window=window, quantile="0.5")
            lead.add(_quantile(times, 0.9), window=window, quantile="0.9")

        restored = []
        for d in inside:
            if d.kind == "deploy" and d.status == "reverted":
                switched, back = _step_end(d, "switch"), _step_end(d, "revert")
                if switched is not None and back is not None:
                    restored.append(max(0.0, back - switched))
        restore.add(_quantile(restored, 0.5), window=window, quantile="0.5")
        restore.add(max(restored) if restored else None, window=window, quantile="1")

    last_lead = Metric(
        "lmops_delivery_last_lead_time_seconds",
        "The newest successful deploy: commit to staging (total), commit to CI "
        "passing on master (ci), CI passing to deployed (release)",
    )
    newest = next(
        (
            d
            for d in sorted(ended, key=lambda d: d.finished_at, reverse=True)  # type: ignore[arg-type, return-value]
            if d.kind == "deploy" and d.status == "succeeded" and d.sha in committed
        ),
        None,
    )
    if newest is not None:
        end, start = newest.finished_at.timestamp(), committed[newest.sha]  # type: ignore[union-attr]
        last_lead.add(max(0.0, end - start), part="total")
        passed = ci_passed.get(newest.sha)
        if passed is not None:
            last_lead.add(max(0.0, passed - start), part="ci")
            last_lead.add(max(0.0, end - passed), part="release")

    last_end = Metric(
        "lmops_delivery_last_deployment_timestamp_seconds",
        "When the newest deployment of each kind and result ended (Unix time)",
    )
    newest_end: dict[tuple[str, str], float] = {}
    for d in ended:
        key, at = (d.kind, d.status), d.finished_at.timestamp()  # type: ignore[union-attr]
        newest_end[key] = max(newest_end.get(key, at), at)
    for (kind, status), at in sorted(newest_end.items()):
        last_end.add(at, kind=kind, status=status)

    running = Metric(
        "lmops_delivery_deployment_running", "1 while a staging deployment is running"
    )
    running.add(int(any(d.status == "running" for d in history)))
    return [
        counts,
        failure_ratio,
        lead,
        lead_count,
        last_lead,
        restore,
        last_end,
        running,
    ]


# ---- one export ------------------------------------------------------------------


@dataclass
class ExportReport:
    correlation_id: str
    files: dict[str, int] = field(default_factory=dict)  # file -> samples
    ci: str | None = None
    repo: str | None = None
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        text = (
            "; ".join(f"{name}: {n} samples" for name, n in self.files.items())
            or "nothing written"
        )
        if self.errors:
            text += "; errors: " + "; ".join(self.errors)
        return text


def _samples(metrics: Sequence[Metric]) -> int:
    return sum(len(metric.samples) for metric in metrics)


async def export(
    *,
    directory: Path,
    fetch_ci: Callable[[], Awaitable[dict[str, Any]]],
    fetch_history: Callable[[], Awaitable[list[Deployment]]],
    cid: str,
    fetch_repo: Callable[[], Awaitable[dict[str, Any]]] | None = None,
    now: float | None = None,
    write: bool = True,
) -> ExportReport:
    report = ExportReport(correlation_id=cid)
    now = time.time() if now is None else now

    master_runs: list[dict[str, Any]] | None = None
    try:
        data = await fetch_ci()
        freshness = data.get("freshness") or {}
        # Commit and CI times don't change: lead time can use them either way.
        master_runs = list(data.get("master_runs") or [])
        if freshness.get("source") == "stale":
            raise ValueError(
                f"GitHub isn't answering (the cicd server's data is from {freshness.get('as_of')})"
            )
        metrics = ci_metrics(data)
        text = render(metrics)
        if write:
            write_atomic(directory, CI_FILE, text)
        report.files[CI_FILE] = _samples(metrics)
        report.ci = str(data.get("summary") or "")
    except (SessionError, KeyError, TypeError, ValueError, OSError) as err:
        message = err.message if isinstance(err, SessionError) else str(err)
        report.errors.append(f"CI: {message}; {CI_FILE} left as it was")

    try:
        history = await fetch_history()
        metrics = delivery_metrics(history, master_runs, now)
        text = render(metrics)
        if write:
            write_atomic(directory, DELIVERY_FILE, text)
        report.files[DELIVERY_FILE] = _samples(metrics)
    except (StoreError, ValueError, OSError) as err:
        report.errors.append(f"deploy history: {err}; {DELIVERY_FILE} left as it was")

    if fetch_repo is not None:
        try:
            data = await fetch_repo()
            metrics = repo_metrics(data)
            text = render(metrics)
            if write:
                write_atomic(directory, REPO_FILE, text)
            report.files[REPO_FILE] = _samples(metrics)
            report.repo = str(data.get("summary") or "")
        except (SessionError, KeyError, TypeError, ValueError, OSError) as err:
            message = err.message if isinstance(err, SessionError) else str(err)
            report.errors.append(f"repo: {message}; {REPO_FILE} left as it was")
    return report


# ---- command line ----------------------------------------------------------------


async def fetch_ci_metrics(
    settings: AgentSettings,
    key: str,
    *,
    cid: str,
    workflow: str,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """One get_ci_metrics call as `metrics-exporter` (one audit line per export)."""
    async with McpSession(
        settings.cicd_url,
        key,
        identity=settings.identity,
        correlation_id=cid,
        read_timeout_s=settings.cicd_timeout_s,
        transport=transport,
    ) as cicd:
        outcome = await cicd.call("get_ci_metrics", {"workflow": workflow})
    if not outcome.ok:
        raise SessionError(
            str(outcome.error_code),
            str((outcome.data or {}).get("message")),
            "see the cicd server",
        )
    return dict(outcome.data)


async def fetch_repo_health(
    settings: AgentSettings,
    key: str,
    *,
    cid: str,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """One get_repo_health call on the git server (item 14b)."""
    async with McpSession(
        settings.git_url,
        key,
        identity=settings.identity,
        correlation_id=cid,
        read_timeout_s=settings.git_timeout_s,
        transport=transport,
    ) as git:
        outcome = await git.call("get_repo_health", {})
    if not outcome.ok:
        raise SessionError(
            str(outcome.error_code),
            str((outcome.data or {}).get("message")),
            "see the git server",
        )
    return dict(outcome.data)


async def run(args: argparse.Namespace) -> int:
    try:
        env = load_env(args.env_file, {})
        settings = load_agent_settings(env)
        problems: list[str] = []
        store = Store(store_settings(env, problems), application="lm-ops-exporter")
        workflow = env.get("LM_OPS_METRICS_WORKFLOW", "ci.yml")
        if not _WORKFLOW.match(workflow):
            problems.append(
                f"LM_OPS_METRICS_WORKFLOW: {workflow} isn't a workflow file name"
            )
        directory = Path(env.get("LM_OPS_METRICS_DIR", DEFAULT_DIR)).expanduser()
        raise_problems(problems)
        key = read_key_file(settings.key_file)
    except (ConfigError, ValueError, OSError) as err:
        print(err, file=sys.stderr)
        return 2
    cid = args.correlation_id or correlation_id(settings.identity, "export")

    async def fetch_ci() -> dict[str, Any]:
        return await fetch_ci_metrics(settings, key, cid=cid, workflow=workflow)

    async def fetch_history() -> list[Deployment]:
        return await deployments.since(store, DELIVERY_DAYS)

    async def fetch_repo() -> dict[str, Any]:
        return await fetch_repo_health(settings, key, cid=cid)

    report = await export(
        directory=directory,
        fetch_ci=fetch_ci,
        fetch_history=fetch_history,
        fetch_repo=fetch_repo,
        cid=cid,
        write=not args.check,
    )
    if args.check:
        print(
            f"Identity: {settings.identity}; cicd: {settings.cicd_url}; "
            f"git: {settings.git_url}"
        )
        try:
            directory.mkdir(parents=True, exist_ok=True)
            writable = os.access(directory, os.W_OK)
        except OSError:
            writable = False
        if writable:
            print(f"Folder: {directory} (writable)")
        else:
            report.errors.append(f"the folder {directory} can't be written")
        if report.ci is not None:
            print(f"CI: OK. {report.ci}")
        if report.repo is not None:
            print(f"Repo: OK. {report.repo}")
        if DELIVERY_FILE in report.files:
            print(
                f"Ops store: OK. {report.files[DELIVERY_FILE]} delivery samples "
                f"from the last {DELIVERY_DAYS} days."
            )
        for error in report.errors:
            print(f"FAILED: {error}")
        print(
            "Check passed: nothing written." if not report.errors else "Check failed."
        )
    elif args.json:
        print(json.dumps(asdict(report) | {"summary": report.summary()}))
    else:
        print(report.summary())
    return 1 if report.errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ops.metrics.exporter", description=__doc__.split("\n\n")[0]
    )
    parser.add_argument("--env-file", type=Path, help="KEY=VALUE settings file")
    parser.add_argument("--correlation-id", help="the export event's correlation ID")
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument(
        "--check", action="store_true", help="fetch and compute, but write nothing"
    )
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
