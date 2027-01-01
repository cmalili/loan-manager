"""The `containers` server's work: staging's app services under lmops's rootless Docker.

Reads: status, logs, health and smoke checks, deploy plans, deployments.
Writes: backups, deploys and rollbacks. A deploy runs in the background:

  backup -> pull -> migrate -> seed -> switch -> ready -> smoke
            (any failure after the switch puts the previous images back)

Only the backend and frontend containers are this server's. The database,
the network and the ops store belong to Terraform (item 9) and are only read.
Migrations aren't reverted automatically: a revert puts the previous images
back on the migrated database, which is why migrations add before they remove.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import httpx2

from ops.common import deployments
from ops.common.docker import DockerClient, DockerError
from ops.common.errors import ErrorCode, OpsError
from ops.common.github import GitHubClient
from ops.common.incidents import Incident, IncidentRepo
from ops.common.policy import Policy
from ops.common.redact import redact
from ops.common.registry import RegistryClient
from ops.common.risk import ChangedFile, assess
from ops.common.store import Store, StoreError
from ops.servers.containers import staging
from ops.servers.containers.config import ContainersSettings
from ops.servers.containers.models import (
    BackupInfo,
    ContainerInfo,
    DeployCommit,
    DeploymentInfo,
    DeploymentStarted,
    DeploymentStep,
    DeployPlan,
    DeployRisk,
    HealthCheck,
    HealthReport,
    RestartStarted,
    RiskFactorInfo,
    RollbackRequest,
    ServiceLogs,
    ServiceStatus,
)

_SHA = re.compile(r"^[0-9a-f]{40}$")
MIGRATIONS = "backend/alembic/versions/"
JOB_LOG_LINES = 400  # enough to count every migration a first deploy applies
CHANGED_FILES_SHOWN = 60
COMMITS_SHOWN = 20
LOG_LINES_MAX = 200
LOG_BYTES_MAX = 32_768
JOB_TIMEOUT_S = 300
# Item 13a.
RESTARTABLE = ("backend", "frontend")
INCIDENT_TTL_S = 30.0
RUNBOOK_DIR = "docs/ops/runbooks"
RUNBOOK_TTL_S = 600.0
# The runbooks this server serves, and the alerts each is for.
RUNBOOKS: dict[str, tuple[str, tuple[str, ...]]] = {
    "staging-down": (
        "Staging is down",
        ("StagingBackendDown", "StagingNotReady", "StagingFrontendDown"),
    ),
    "database-down": ("Staging's database is down", ("StagingNotReady",)),
    "high-error-rate": (
        "Staging fails or slows requests",
        ("StagingHighErrorRate", "StagingSlowResponses"),
    ),
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def printable_line(text: str, limit: int = 120) -> str:
    """One line of untrusted text (a commit title): no control characters, bounded."""
    return _CONTROL.sub("?", text).strip()[:limit]


def short(sha: str | None) -> str:
    return sha[:12] if sha else "none"


class StepFailed(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(detail)
        self.step = step
        self.detail = detail


class ContainersService:
    def __init__(
        self,
        settings: ContainersSettings,
        *,
        docker: DockerClient,
        github: GitHubClient,
        registry: RegistryClient,
        store: Store | None,
        policy: Callable[[], Policy],
        http: httpx2.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        poll_s: float = 3.0,
        incidents: IncidentRepo | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.docker = docker
        self.github = github
        self.repo = github.repo
        self.registry = registry
        self.store = store
        self._policy = policy
        self.http = http or httpx2.AsyncClient(timeout=10.0)
        self._sleep = sleep
        self._poll_s = poll_s
        self._tasks: set[asyncio.Task[None]] = set()
        self._recovered = False
        # Item 13a: the private incidents repository, read as lm-ops-reader.
        self.incidents = incidents
        self._clock = clock
        self._open_cache: tuple[float, list[Incident]] | None = None
        self._runbooks: dict[str, tuple[float, str]] = {}

    # ---- helpers ------------------------------------------------------------

    def _need_store(self) -> Store:
        if self.store is None or self.store.setup_problem():
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "Deployments need the ops store, and it isn't set up.",
                remediation="Set up the ops store (docs/ops/events.md).",
            )
        return self.store

    async def _store_call(self, call: Awaitable[Any]) -> Any:
        try:
            return await call
        except StoreError as err:
            raise OpsError(ErrorCode.UPSTREAM_UNAVAILABLE, f"Ops store: {err}") from err

    async def _recover(self) -> None:
        """Deployments a stopped server left 'running' would hold the lock forever."""
        if self._recovered:
            return
        store = self._need_store()
        await self._store_call(store.require_schema())
        ids = await self._store_call(deployments.interrupt(store))
        self._recovered = True
        if ids:
            logging.warning("Marked interrupted deployments as failed: %s", ids)
            # Stopped between renaming the old containers and starting the new
            # ones: put the old ones back, so the next deploy can revert to them.
            for spec in staging.SERVICES.values():
                kept = spec.container + staging.PREVIOUS
                if await self.docker.inspect(
                    spec.container
                ) is None and await self.docker.inspect(kept):
                    await self.docker.rename(kept, spec.container)
                    await self.docker.start(spec.container)
                    logging.warning("Put %s back after the interruption", kept)

    def secrets(self) -> staging.StagingSecrets:
        def read(name: str) -> str:
            path = self.settings.secret_path(name)
            try:
                return path.read_text(encoding="utf-8").strip()
            except OSError as err:
                raise OpsError(
                    ErrorCode.UPSTREAM_UNAVAILABLE,
                    f"Can't read the staging secret {path.name}.",
                    remediation="Create it as lmops (docs/ops/containers.md, setup).",
                ) from err

        return staging.StagingSecrets(
            db_password=read("db_password"),
            auth_secret=read("auth_secret"),
            smoke_password=read("smoke_password"),
        )

    def image(self, service: str, sha: str) -> str:
        return f"{self.settings.images[service]}:{sha}"

    def scrub(self, text: str) -> str:
        """Pattern redaction, then the staging secrets' exact values."""
        text, _ = redact(text)
        try:
            secrets = self.secrets()
        except OpsError:
            return text
        for value in (secrets.db_password, secrets.auth_secret, secrets.smoke_password):
            if len(value) >= 8:
                text = text.replace(value, "[REDACTED]")
        return text

    # ---- status, logs, health -------------------------------------------------

    def _container_info(
        self, service: str, name: str, info: dict[str, Any] | None
    ) -> ContainerInfo:
        if info is None:
            return ContainerInfo(
                service=service,
                container=name,
                state="missing",
                health=None,
                sha=None,
                started_at=None,
            )
        state = info.get("State", {})
        labels = info.get("Config", {}).get("Labels") or {}
        return ContainerInfo(
            service=service,
            container=name,
            state=state.get("Status", "unknown"),
            health=(state.get("Health") or {}).get("Status"),
            sha=labels.get(staging.LABEL_SHA),
            started_at=state.get("StartedAt"),
        )

    async def status(self) -> ServiceStatus:
        desired: deployments.Deployment | None = None
        active: deployments.Deployment | None = None
        note = ""
        if self.store is not None and not self.store.setup_problem():
            try:
                desired = await deployments.current(self.store)
                active = await deployments.running(self.store)
            except StoreError as err:
                note = f" (ops store unavailable: {err})"
        services = [
            self._container_info(
                name, spec.container, await self.docker.inspect(spec.container)
            )
            for name, spec in staging.SERVICES.items()
        ]
        database = self._container_info(
            "database", staging.DATABASE, await self.docker.inspect(staging.DATABASE)
        )
        desired_sha = desired.sha if desired else None
        in_sync = bool(desired_sha) and all(
            s.state == "running"
            and s.health in ("healthy", None)
            and s.sha == desired_sha
            for s in services
        )
        parts = [
            f"{s.service} {s.state}{'/' + s.health if s.health else ''} at {short(s.sha)}"
            for s in services
        ]
        summary = (
            f"Desired {short(desired_sha)}; "
            + "; ".join(parts)
            + f"; database {database.state}{'/' + database.health if database.health else ''}."
            + (f" Deployment #{active.id} is running." if active else "")
            + (
                ""
                if in_sync or not desired_sha
                else " Not in sync with the desired commit."
            )
            + note
        )
        return ServiceStatus(
            desired_sha=desired_sha,
            in_sync=in_sync,
            running_deployment=active.id if active else None,
            services=services,
            database=database,
            summary=summary,
        )

    async def logs(self, service: str, lines: int) -> ServiceLogs:
        names = {name: spec.container for name, spec in staging.SERVICES.items()}
        names["database"] = staging.DATABASE
        if service not in names:
            raise OpsError(
                ErrorCode.INVALID_INPUT, "service is backend, frontend or database."
            )
        lines = max(1, min(lines, LOG_LINES_MAX))
        container = names[service]
        if await self.docker.inspect(container) is None:
            raise OpsError(ErrorCode.NOT_FOUND, f"{container} doesn't exist.")
        text = self.scrub(await self.docker.logs(container, tail=lines))
        truncated = len(text.encode()) > LOG_BYTES_MAX
        if truncated:
            text = text.encode()[-LOG_BYTES_MAX:].decode("utf-8", errors="replace")
        return ServiceLogs(
            service=service,
            container=container,
            lines=lines,
            text=text,
            truncated=truncated,
        )

    async def _get(
        self, url: str, **kwargs: Any
    ) -> tuple[httpx2.Response | None, int, str]:
        method = kwargs.pop("method", "GET")
        start = time.monotonic()
        for attempt in (1, 2):
            try:
                response = await self.http.request(method, url, **kwargs)
            except httpx2.RemoteProtocolError as err:
                # The server closed a kept-alive connection (uvicorn does after an
                # unhandled error): a read is safe to send again, once.
                if method == "GET" and attempt == 1:
                    continue
                return None, int((time.monotonic() - start) * 1000), type(err).__name__
            except httpx2.HTTPError as err:
                return None, int((time.monotonic() - start) * 1000), type(err).__name__
            return response, int((time.monotonic() - start) * 1000), ""
        raise AssertionError("unreachable")

    async def _check(self, name: str, url: str) -> HealthCheck:
        response, ms, error = await self._get(url)
        if response is None:
            return HealthCheck(
                name=name, ok=False, detail=f"no answer ({error})", ms=ms
            )
        ok = response.status_code == 200
        return HealthCheck(
            name=name, ok=ok, detail=f"HTTP {response.status_code}", ms=ms
        )

    async def smoke(self) -> list[HealthCheck]:
        """Logs in as the smoke-test user and reads the fake data like a person would."""
        api = f"{self.settings.api_url}/api/v1"
        response, ms, error = await self._get(
            f"{api}/auth/login",
            method="POST",
            json={
                "email": self.settings.smoke_email,
                "password": self.secrets().smoke_password,
            },
        )
        token = None
        if response is not None and response.status_code == 200:
            try:
                token = response.json().get("access_token")
            except ValueError:
                token = None
        checks = [
            HealthCheck(
                name="smoke: log in",
                ok=bool(token),
                detail="signed in as the smoke-test user"
                if token
                else (
                    f"HTTP {response.status_code}" if response is not None else error
                ),
                ms=ms,
            )
        ]
        if not token:
            return checks
        headers = {"Authorization": f"Bearer {token}"}
        for name, path, check in (
            ("smoke: borrowers", "/borrowers/", self._has_fake_borrowers),
            ("smoke: overdue loans", "/reports/overdue-loans", None),
            ("smoke: dashboard", "/reports/dashboard-summary", None),
        ):
            response, ms, error = await self._get(f"{api}{path}", headers=headers)
            if response is None:
                checks.append(
                    HealthCheck(
                        name=name, ok=False, detail=f"no answer ({error})", ms=ms
                    )
                )
                continue
            ok = response.status_code == 200
            detail = f"HTTP {response.status_code}"
            if ok and check is not None:
                ok, detail = check(response)
            checks.append(HealthCheck(name=name, ok=ok, detail=detail, ms=ms))
        return checks

    @staticmethod
    def _has_fake_borrowers(response: httpx2.Response) -> tuple[bool, str]:
        try:
            rows = response.json()
        except ValueError:
            return False, "not JSON"
        fake = [r for r in rows if "(fake)" in str(r.get("full_name", ""))]
        if not fake:
            return False, f"{len(rows)} borrowers, none of the fake ones"
        return True, f"{len(rows)} borrowers, {len(fake)} fake"

    async def health(self) -> HealthReport:
        checks = [
            await self._check("backend /health", f"{self.settings.api_url}/health"),
            await self._check("backend /ready", f"{self.settings.api_url}/ready"),
            await self._check("frontend /login", f"{self.settings.frontend_url}/login"),
        ]
        if checks[1].ok:
            checks += await self.smoke()
        ok = all(c.ok for c in checks)
        failed = [c.name for c in checks if not c.ok]
        return HealthReport(
            ok=ok,
            checks=checks,
            summary="Staging is healthy and the smoke test passed."
            if ok
            else "Failing: " + ", ".join(failed) + ".",
        )

    # ---- backups --------------------------------------------------------------

    async def backup(self, reason: str = "manual") -> BackupInfo:
        """pg_dump of staging's database into lmops's backup folder (0600 files)."""
        folder = self.settings.backup_dir
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(folder, 0o700)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        tag = re.sub(r"[^a-z0-9-]", "-", reason.lower())[:40]
        path = folder / f"staging-{stamp}-{tag}.dump"
        if await self.docker.inspect(staging.DATABASE) is None:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"{staging.DATABASE} doesn't exist.",
                remediation="Apply the platform configuration (docs/ops/platform.md).",
            )
        code, size, err = await self.docker.exec_to_file(
            staging.DATABASE,
            [
                "pg_dump",
                "-U",
                staging.DATABASE_USER,
                "-d",
                staging.DATABASE_NAME,
                "--format=custom",
            ],
            path,
        )
        if code != 0 or size == 0:
            path.unlink(missing_ok=True)
            detail = self.scrub(err.strip()[-300:])
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                f"pg_dump failed (exit {code}): {detail}",
                remediation="get_service_logs service=database",
            )
        backups = sorted(folder.glob("staging-*.dump"), key=lambda p: p.stat().st_mtime)
        for old in backups[: max(0, len(backups) - self.settings.backups_kept)]:
            old.unlink(missing_ok=True)
        return BackupInfo(
            file=path.name,
            bytes=size,
            created_at=now(),
            kept=self.settings.backups_kept,
        )

    # ---- plans ----------------------------------------------------------------

    async def _ci_state(self, sha: str) -> str:
        data = await self.github.get_json(
            f"/repos/{self.repo}/actions/workflows/ci.yml/runs",
            {"head_sha": sha, "per_page": 10},
        )
        runs = sorted(
            data.get("workflow_runs") or [],
            key=lambda r: r.get("created_at", ""),
            reverse=True,
        )
        if not runs:
            return "none"
        run = runs[0]
        if run.get("status") != "completed":
            return "running"
        return str(run.get("conclusion") or "unknown")

    async def _compare(self, base: str, head: str) -> dict[str, Any]:
        return await self.github.get_json(f"/repos/{self.repo}/compare/{base}...{head}")

    async def plan(self, sha: str, kind: str = "deploy") -> DeployPlan:
        if not _SHA.match(sha):
            raise OpsError(
                ErrorCode.INVALID_INPUT, "sha is a full 40-character commit SHA."
            )
        store = self._need_store()
        await self._recover()
        await self.github.get_json(
            f"/repos/{self.repo}/commits/{sha}"
        )  # NOT_FOUND if unknown
        master = await self._compare(sha, self.settings.default_branch)
        on_master = master.get("status") in ("ahead", "identical")
        ci = await self._ci_state(sha)
        images = {
            service: await self.registry.digest(repo.rsplit("/", 1)[-1], sha)
            is not None
            for service, repo in self.settings.images.items()
        }
        current = await self._store_call(deployments.current(store))
        active = await self._store_call(deployments.running(store))
        freeze = await self._store_call(store.freeze_state())
        threshold = self._policy().approvals.risk_threshold

        files: list[dict[str, Any]] = []
        commits: list[dict[str, Any]] = []
        direction = "first"
        migrations: list[str] = []
        risk: DeployRisk | None = None
        if current is not None:
            if current.sha == sha:
                direction = "same"
            else:
                forward = await self._compare(current.sha, sha)
                status = forward.get("status")
                if status == "ahead":
                    direction = "forward"
                    files = forward.get("files") or []
                    commits = forward.get("commits") or []
                elif status == "behind":
                    direction = "back"
                    # What the older commit doesn't have: those migrations stay applied.
                    undone = await self._compare(sha, current.sha)
                    files = undone.get("files") or []
                    commits = undone.get("commits") or []
                else:
                    direction = "unrelated"
                    files = forward.get("files") or []
                    commits = forward.get("commits") or []
            migrations = [
                f["filename"]
                for f in files
                if f["filename"].startswith(MIGRATIONS)
                and f["filename"].endswith(".py")
                and f.get("status") in ("added", "renamed", "modified")
            ]
            assessed = assess(
                [
                    ChangedFile(
                        f["filename"], f.get("additions", 0), f.get("deletions", 0)
                    )
                    for f in files
                ],
                threshold=threshold,
            )
            risk = DeployRisk(
                score=assessed.score,
                level=assessed.level,
                threshold=threshold,
                factors=[
                    RiskFactorInfo(
                        name=f.name,
                        weight=f.weight,
                        reason=f.reason,
                        files=list(f.files),
                    )
                    for f in assessed.factors
                ],
            )

        reasons: list[str] = []
        if kind == "rollback":
            reasons.append("rollbacks always need an approval")
        if current is None:
            reasons.append("first deploy: there's no earlier version to compare with")
        if not on_master:
            reasons.append(f"not on {self.settings.default_branch}")
        if risk is not None and risk.score >= threshold:
            reasons.append(
                f"risk {risk.score} ({risk.level}) reaches the threshold {threshold}"
            )
        if direction == "unrelated":
            reasons.append("the commit isn't a descendant of the deployed one")

        blockers: list[str] = []
        if ci != "success":
            blockers.append(f"CI for {short(sha)} is {ci}, not success")
        missing = [service for service, ok in images.items() if not ok]
        if missing:
            blockers.append(
                f"GHCR has no {' and '.join(missing)} image for {short(sha)} "
                "(images are published for master, or by a CI run with publish_images)"
            )
        if freeze.frozen:
            blockers.append(f"writes are frozen: {freeze.reason}")
        if active is not None:
            blockers.append(
                f"{'platform apply' if active.kind == deployments.APPLY else 'deployment'}"
                f" #{active.id} is running"
            )
        if kind == "deploy" and self.incidents is not None:
            # Design 5.3: deploys wait during an incident; rollbacks don't (D69).
            try:
                open_now = await self.open_incidents()
            except OpsError as err:
                blockers.append(
                    f"can't tell whether an incident is open ({err.message[:120]})"
                )
            else:
                if open_now:
                    numbers = ", ".join(f"#{i.number}" for i in open_now)
                    blockers.append(
                        f"incident {numbers} is open: deploys wait until it's "
                        "resolved (a rollback may go ahead)"
                    )
        if kind == "deploy" and direction == "back":
            blockers.append(
                f"{short(sha)} is older than the deployed {short(current.sha if current else None)}; "
                "going back is rollback_application (it skips migrations)"
            )
        incident = None
        if kind == "rollback":
            earlier = await self._store_call(deployments.succeeded_shas(store))
            if sha not in earlier:
                blockers.append(f"{short(sha)} was never deployed successfully")
            elif current is not None and sha == current.sha:
                blockers.append(f"{short(sha)} is already the deployed commit")
            incident = await self._requested_for(sha)

        what = "Roll back to" if kind == "rollback" else "Deploy"
        summary = (
            f"{what} {short(sha)} (CI {ci}; "
            f"{'on' if on_master else 'not on'} {self.settings.default_branch}); "
            f"currently {short(current.sha if current else None)}, {direction}"
            + (f"; risk {risk.score} ({risk.level})" if risk else "")
            + (f"; {len(migrations)} migration(s)" if migrations else "")
            + (f"; asked for by incident #{incident}" if incident else "")
            + ". "
            + ("Blocked: " + "; ".join(blockers) + "." if blockers else "Ready.")
            + (
                " Needs Christopher's approval: " + "; ".join(reasons) + "."
                if reasons
                else ""
            )
        )
        return DeployPlan(
            kind=kind,
            sha=sha,
            on_master=on_master,
            ci=ci,
            images=images,
            current_sha=current.sha if current else None,
            direction=direction,
            files_changed=len(files),
            changed_files=[f["filename"] for f in files[:CHANGED_FILES_SHOWN]],
            commits=[
                DeployCommit(
                    sha=short(c.get("sha")),
                    title=printable_line(
                        ((c.get("commit") or {}).get("message") or "").split("\n")[0]
                    ),
                )
                # GitHub lists them oldest first.
                for c in reversed(commits[-COMMITS_SHOWN:])
            ],
            migrations=migrations,
            risk=risk,
            needs_approval=bool(reasons),
            approval_reasons=reasons,
            blockers=blockers,
            summary=summary,
            incident=incident,
        )

    async def _requested_for(self, sha: str) -> int | None:
        """The incident that asked for a rollback to this commit (item 13b, D77):
        this server's own rollback_requested event, within the approval window.
        Best effort: without it the rollback is simply not linked."""
        from ops.events.queue import requested_rollback

        try:
            return await requested_rollback(
                self._need_store(), sha, hours=self._policy().approvals.expire_hours
            )
        except StoreError as err:
            logging.warning("Rollback request lookup failed: %s", err)
            return None

    # ---- incidents (item 13a, D66) --------------------------------------------

    def _need_incidents(self) -> IncidentRepo:
        if self.incidents is None:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE,
                "This server can't read the incidents repository.",
                remediation="Give lm-ops-reader Issues: read and install it on the "
                "incidents repository (docs/ops/containers.md, item 13a).",
            )
        return self.incidents

    async def open_incidents(self, *, fresh: bool = False) -> list[Incident]:
        """Open incidents the monitoring server opened; cached 30 s unless fresh."""
        at = self._clock()
        if not fresh and self._open_cache and at - self._open_cache[0] < INCIDENT_TTL_S:
            return self._open_cache[1]
        found = await self._need_incidents().open_incidents()
        self._open_cache = (at, found)
        return found

    async def incident_open(self) -> bool:
        """The policy condition `incident_open` (the policy fails it closed on errors)."""
        return bool(await self.open_incidents())

    async def _open_incident(self, number: int) -> Incident:
        """Incident `number`, read now. Only one the monitoring server opened
        counts (NOT_FOUND otherwise), and it must still be open."""
        incident = await self._need_incidents().get(number)
        if not incident.open:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Incident #{number} is resolved: incident-only actions need an open one.",
                remediation="get_incidents on the monitoring server lists the open ones.",
            )
        return incident

    async def restart(
        self,
        service: str,
        incident: int,
        *,
        requested_by: str,
        correlation_id: str | None,
    ) -> RestartStarted:
        """Restarts an app service during an open incident (design 4.5, D67, D68)."""
        if service not in RESTARTABLE:
            raise OpsError(
                ErrorCode.INVALID_INPUT,
                "service is backend or frontend: the database belongs to Terraform.",
            )
        store = self._need_store()
        await self._recover()
        await self._open_incident(incident)
        current = await self._store_call(deployments.current(store))
        if current is None:
            raise OpsError(
                ErrorCode.CONFLICT,
                "Nothing is deployed yet: there's nothing to restart.",
            )
        done = await self._store_call(
            deployments.restarts(store, incident=incident, service=service)
        )
        limit = self.settings.restarts_per_incident
        if done >= limit:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{service} was restarted {done} time(s) during incident #{incident}, "
                f"the most one incident allows ({limit}).",
                remediation="Restarting again won't help: request a rollback "
                "(request_rollback) if errors began with the last deploy, or leave it "
                "to Christopher.",
                context={"restarts": done, "limit": limit},
            )
        deployment_id = await self._store_call(
            deployments.start(
                store,
                kind="restart",
                sha=current.sha,
                previous_sha=current.sha,
                requested_by=requested_by,
                correlation_id=correlation_id,
                approval_run_id=None,
                incident=incident,
                service=service,
            )
        )
        if deployment_id is None:
            active = await self._store_call(deployments.running(store))
            what = (
                f"{active.kind.capitalize()} #{active.id}" if active else "A deployment"
            )
            raise OpsError(
                ErrorCode.CONFLICT,
                f"{what} is running: a restart waits for it (one at a time).",
                retry_safe=True,
            )
        task = asyncio.create_task(
            self._restart_run(deployment_id, service, current.sha)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return RestartStarted(
            deployment_id=deployment_id,
            service=service,
            incident=incident,
            sha=current.sha,
            restarts_left=limit - done - 1,
            message=f"Restarting {service} for incident #{incident} (deployment "
            f"#{deployment_id}); get_deployment_status shows when it's ready.",
        )

    async def _restart_run(self, deployment_id: int, service: str, sha: str) -> None:
        store = self._need_store()
        steps: list[dict[str, Any]] = []
        spec = staging.SERVICES[service]

        async def step(name: str, work: Callable[[], Awaitable[str]]) -> None:
            entry = {
                "name": name,
                "status": "running",
                "detail": "",
                "started_at": now(),
                "finished_at": None,
            }
            steps.append(entry)
            try:
                detail = await work()
                entry.update(status="ok", detail=detail)
            except StepFailed as failure:
                entry.update(status="failed", detail=failure.detail)
                raise
            except (OpsError, DockerError) as err:
                detail = err.message if isinstance(err, OpsError) else str(err)
                entry.update(status="failed", detail=detail[:500])
                raise StepFailed(name, detail[:500]) from err
            finally:
                entry["finished_at"] = now()
                try:
                    await deployments.save_steps(store, deployment_id, steps)
                except StoreError:
                    pass

        async def do_restart() -> str:
            if await self.docker.inspect(spec.container) is None:
                raise StepFailed(
                    "restart",
                    f"{spec.container} doesn't exist: a deploy or a rollback recreates it",
                )
            await self.docker.stop(spec.container, 30)
            await self.docker.start(spec.container)
            return f"stopped and started {spec.container} ({short(sha)})"

        async def do_ready() -> str:
            waited = await self._wait_ready()
            return f"backend /ready and frontend /login answered after {waited} s"

        try:
            await step("restart", do_restart)
            await step("ready", do_ready)
        except StepFailed as failure:
            await self._finish_quietly(store, deployment_id, "failed", failure.detail)
            return
        except Exception as err:  # noqa: BLE001 - never leave the lock held
            await self._finish_quietly(
                store, deployment_id, "failed", f"internal error: {type(err).__name__}"
            )
            return
        await self._finish_quietly(store, deployment_id, "succeeded", "")

    def _apply_info(
        self, d: deployments.Deployment, steps: list[DeploymentStep]
    ) -> DeploymentInfo:
        """A platform apply by the iac server (item 15a): same lock, no app change."""
        what = f"Platform apply #{d.id} ({d.service})"
        return DeploymentInfo(
            id=d.id,
            kind=d.kind,
            sha=d.sha,
            previous_sha=d.previous_sha,
            status=d.status,
            requested_by=d.requested_by,
            approval_run_id=d.approval_run_id,
            steps=steps,
            error=d.error or None,
            created_at=d.created_at.isoformat(timespec="seconds"),
            finished_at=d.finished_at.isoformat(timespec="seconds")
            if d.finished_at
            else None,
            summary={
                "running": f"{what} is running.",
                "succeeded": f"{what} succeeded.",
            }.get(d.status, f"{what} failed: {d.error}"),
            incident=d.incident,
            service=d.service,
        )

    def _restart_info(
        self, d: deployments.Deployment, steps: list[DeploymentStep]
    ) -> DeploymentInfo:
        what = f"Restart #{d.id} of {d.service} (incident #{d.incident})"
        last = steps[-1] if steps else None
        summary = {
            "running": f"{what} is running" + (f" ({last.name})" if last else "") + ".",
            "succeeded": f"{what}: back and ready, at {short(d.sha)}.",
            "reverted": f"{what} was reverted.",
            "failed": f"{what} failed: {d.error}",
        }[d.status]
        return DeploymentInfo(
            id=d.id,
            kind=d.kind,
            sha=d.sha,
            previous_sha=d.previous_sha,
            status=d.status,
            requested_by=d.requested_by,
            approval_run_id=d.approval_run_id,
            steps=steps,
            error=d.error or None,
            created_at=d.created_at.isoformat(timespec="seconds"),
            finished_at=d.finished_at.isoformat(timespec="seconds")
            if d.finished_at
            else None,
            summary=summary,
            incident=d.incident,
            service=d.service,
        )

    async def request_rollback(
        self,
        incident: int,
        reason: str,
        *,
        requested_by: str,
    ) -> RollbackRequest:
        """Asks the deployment agent to roll back to the last good commit (D70).
        This server only queues the request: the deployment agent asks
        Christopher (rollbacks always need an approval) and rolls back."""
        store = self._need_store()
        await self._open_incident(incident)
        current, target = await self._store_call(deployments.rollback_target(store))
        if current is None or target is None:
            raise OpsError(
                ErrorCode.CONFLICT,
                "No earlier successful deployment to roll back to.",
                remediation="Leave it to Christopher: restarting or a fix is all there is.",
            )
        from ops.events.model import SERVER_CONTAINERS, NewEvent
        from ops.events.queue import PublishRefused, enqueue

        try:
            event_id, new = await self._store_call(
                enqueue(
                    store,
                    NewEvent(
                        "rollback_requested",
                        f"rollback:{incident}:{target}",
                        SERVER_CONTAINERS,
                        {
                            "incident": incident,
                            "sha": target,
                            "current_sha": current,
                            "requested_by": requested_by,
                            "reason": reason[:300],
                        },
                    ),
                )
            )
        except PublishRefused as err:
            raise OpsError(
                ErrorCode.UPSTREAM_UNAVAILABLE, f"The request couldn't be queued: {err}"
            ) from err
        return RollbackRequest(
            incident=incident,
            sha=target,
            current_sha=current,
            event_id=event_id,
            duplicate=not new,
            message=(
                f"Asked for a rollback from {short(current)} to {short(target)} "
                f"(event #{event_id}): the deployment agent asks Christopher to approve it."
                if new
                else f"The same rollback was already requested (event #{event_id})."
            ),
        )

    # ---- runbooks (item 13a) ----------------------------------------------------

    async def runbook(self, name: str) -> str:
        """A staging runbook from docs/ops/runbooks on the default branch: the
        reviewed version, never a local copy."""
        if name not in RUNBOOKS:
            raise OpsError(ErrorCode.NOT_FOUND, f"No runbook called {name!r}.")
        path = f"{RUNBOOK_DIR}/{name}.md"
        at = self._clock()
        cached = self._runbooks.get(name)
        if cached and at - cached[0] < RUNBOOK_TTL_S:
            return cached[1]
        try:
            found = await self.github.get_json(
                f"/repos/{self.repo}/contents/{path}",
                params={"ref": self.settings.default_branch},
            )
            text = base64.b64decode(found.get("content") or "").decode("utf-8")
        except OpsError:
            if cached:  # the last good copy, marked
                return f"> Source: {path} (GitHub didn't answer; copy from earlier)\n\n{cached[1]}"
            raise
        page = f"> Source: {path} on {self.settings.default_branch}\n\n{text}"
        self._runbooks[name] = (at, page)
        return page

    # ---- deployments ----------------------------------------------------------

    def _info(self, d: deployments.Deployment) -> DeploymentInfo:
        steps = [DeploymentStep(**s) for s in d.steps]
        last = steps[-1] if steps else None
        if d.kind == "restart":
            return self._restart_info(d, steps)
        if d.kind == deployments.APPLY:
            return self._apply_info(d, steps)
        summary = {
            "running": f"Deployment #{d.id} of {short(d.sha)} is running"
            + (f" ({last.name})" if last else "")
            + ".",
            "succeeded": f"Deployment #{d.id}: {short(d.sha)} is live and passed the smoke test.",
            "reverted": f"Deployment #{d.id} of {short(d.sha)} failed its checks; "
            f"{short(d.previous_sha)} is back.",
            "failed": f"Deployment #{d.id} of {short(d.sha)} failed and needs a person: {d.error}",
        }[d.status]
        return DeploymentInfo(
            id=d.id,
            kind=d.kind,
            sha=d.sha,
            previous_sha=d.previous_sha,
            status=d.status,
            requested_by=d.requested_by,
            approval_run_id=d.approval_run_id,
            steps=steps,
            error=d.error,
            created_at=d.created_at.isoformat(timespec="seconds"),
            finished_at=d.finished_at.isoformat(timespec="seconds")
            if d.finished_at
            else None,
            summary=summary
            + (f" Asked for by incident #{d.incident}." if d.incident else ""),
            incident=d.incident,
        )

    async def deployment(self, deployment_id: int) -> DeploymentInfo:
        store = self._need_store()
        found = await self._store_call(deployments.get(store, deployment_id))
        if found is None:
            raise OpsError(ErrorCode.NOT_FOUND, f"No deployment #{deployment_id}.")
        return self._info(found)

    async def recent(self, limit: int) -> list[DeploymentInfo]:
        store = self._need_store()
        rows = await self._store_call(deployments.recent(store, max(1, min(limit, 50))))
        return [self._info(d) for d in rows]

    async def start(
        self,
        plan: DeployPlan,
        *,
        requested_by: str,
        correlation_id: str | None,
        approval_run_id: int | None,
    ) -> DeploymentStarted:
        """Takes the deploy lock and starts the steps in the background."""
        if plan.blockers:
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Can't {plan.kind} {short(plan.sha)}: "
                + "; ".join(plan.blockers)
                + ".",
                context={"blockers": plan.blockers},
            )
        store = self._need_store()
        previous = plan.current_sha
        if previous is None:
            backend = await self.docker.inspect(staging.SERVICES["backend"].container)
            previous = ((backend or {}).get("Config", {}).get("Labels") or {}).get(
                staging.LABEL_SHA
            )
        deployment_id = await self._store_call(
            deployments.start(
                store,
                kind=plan.kind,
                sha=plan.sha,
                previous_sha=previous,
                requested_by=requested_by,
                correlation_id=correlation_id,
                approval_run_id=approval_run_id,
                # A rollback keeps the incident that asked for it (D77).
                incident=plan.incident if plan.kind == "rollback" else None,
            )
        )
        if deployment_id is None:
            active = await self._store_call(deployments.running(store))
            raise OpsError(
                ErrorCode.CONFLICT,
                f"Deployment #{active.id if active else '?'} is running; one at a time.",
                retry_safe=True,
            )
        task = asyncio.create_task(self._run(deployment_id, plan, previous))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return DeploymentStarted(
            deployment_id=deployment_id,
            status="running",
            sha=plan.sha,
            plan=plan,
            message=f"Deployment #{deployment_id} of {short(plan.sha)} started; "
            "get_deployment_status shows its steps.",
        )

    async def wait_idle(self) -> None:
        """Waits for background deployments (tests and shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _run(
        self, deployment_id: int, plan: DeployPlan, previous: str | None
    ) -> None:
        store = self._need_store()
        steps: list[dict[str, Any]] = []
        switched: list[str] = []
        kept_previous: list[str] = []
        migrated: list[bool] = []  # set once new migrations have run

        async def save() -> None:
            try:
                await deployments.save_steps(store, deployment_id, steps)
            except StoreError:
                pass  # the deployment goes on; its record catches up at the next step

        async def step(name: str, work: Callable[[], Awaitable[str]]) -> None:
            entry = {
                "name": name,
                "status": "running",
                "detail": "",
                "started_at": now(),
                "finished_at": None,
            }
            steps.append(entry)
            await save()
            try:
                detail = await work()
                entry.update(status="ok", detail=detail)
            except StepFailed as failure:
                entry.update(status="failed", detail=failure.detail)
                raise
            except OpsError as err:
                entry.update(status="failed", detail=err.message)
                raise StepFailed(name, err.message) from err
            except Exception as err:  # noqa: BLE001 - recorded, then reverted
                entry.update(
                    status="failed", detail=f"internal error: {type(err).__name__}"
                )
                raise StepFailed(
                    name, f"internal error: {type(err).__name__}: {err}"
                ) from err
            finally:
                entry["finished_at"] = now()
                await save()

        sha = plan.sha
        try:
            secrets = self.secrets()
            env = staging.backend_env(secrets)

            async def do_backup() -> str:
                info = await self.backup(reason=f"before-{plan.kind}-{sha[:12]}")
                return f"{info.file} ({info.bytes} bytes)"

            async def do_pull() -> str:
                for service in staging.SERVICES:
                    await self.docker.pull(self.settings.images[service], sha)
                return "backend and frontend images pulled by commit"

            async def do_migrate() -> str:
                if plan.kind == "rollback":
                    return "skipped: a rollback doesn't run migrations; newer ones stay applied"
                code, logs, applied = await self._job(
                    deployment_id, sha, "migrate", ["alembic", "upgrade", "head"], env
                )
                if code != 0:
                    # One transaction: a failed upgrade leaves the database as it was.
                    raise StepFailed(
                        "migrate", f"alembic upgrade head exited {code}: {logs}"
                    )
                if applied:
                    migrated.append(True)
                return "alembic upgrade head: " + (
                    f"{applied} migration(s) applied" if applied else "nothing to apply"
                )

            async def do_seed() -> str:
                admin_env = env + [
                    f"ADMIN_EMAIL={self.settings.smoke_email}",
                    "ADMIN_FULL_NAME=Staging Smoke Test",
                    f"ADMIN_PASSWORD={secrets.smoke_password}",
                ]
                code, logs, _ = await self._job(
                    deployment_id,
                    sha,
                    "smoke-user",
                    ["python", "scripts/create_admin.py"],
                    admin_env,
                )
                if code != 0:
                    raise StepFailed("seed", f"create_admin.py exited {code}: {logs}")
                count = await self._borrower_count()
                if count:
                    return f"smoke-test user ready; the database has {count} borrowers already"
                seed_env = env + [f"SEED_USER_EMAIL={self.settings.smoke_email}"]
                code, logs, _ = await self._job(
                    deployment_id,
                    sha,
                    "seed",
                    ["python", "scripts/seed_staging.py"],
                    seed_env,
                )
                if code != 0:
                    raise StepFailed("seed", f"seed_staging.py exited {code}: {logs}")
                return "smoke-test user ready; fake data added: " + logs.strip()[-200:]

            async def do_switch() -> str:
                for name, spec in staging.SERVICES.items():
                    old = spec.container + staging.PREVIOUS
                    await self.docker.remove(old, force=True)
                    if await self.docker.inspect(spec.container) is not None:
                        await self.docker.stop(spec.container, 30)
                        await self.docker.rename(spec.container, old)
                        kept_previous.append(name)
                    config = staging.service_config(
                        spec,
                        self.image(name, sha),
                        sha,
                        deployment_id,
                        env if name == "backend" else [],
                    )
                    await self.docker.create(spec.container, config)
                    switched.append(name)
                    await self.docker.start(spec.container)
                return f"started backend and frontend at {short(sha)}" + (
                    f"; kept {', '.join(kept_previous)} at {short(previous)} stopped"
                    if kept_previous
                    else ""
                )

            async def do_ready() -> str:
                waited = await self._wait_ready()
                return f"backend /ready and frontend /login answered after {waited} s"

            async def do_smoke() -> str:
                checks = await self.smoke()
                failed = [c for c in checks if not c.ok]
                if failed:
                    raise StepFailed(
                        "smoke", "; ".join(f"{c.name}: {c.detail}" for c in failed)
                    )
                return "; ".join(f"{c.name}: {c.detail}" for c in checks)

            await step("backup", do_backup)
            await step("pull", do_pull)
            await step("migrate", do_migrate)
            await step("seed", do_seed)
            await step("switch", do_switch)
            await step("ready", do_ready)
            await step("smoke", do_smoke)

            async def do_finish() -> str:
                left: list[str] = []
                for name in kept_previous:
                    old = staging.SERVICES[name].container + staging.PREVIOUS
                    try:
                        await self.docker.remove(old, force=True)
                    except DockerError:
                        left.append(old)  # harmless; the next deploy removes it
                return f"{short(sha)} is live; " + (
                    f"couldn't remove {', '.join(left)} (stopped)"
                    if left
                    else "the previous containers are removed"
                )

            await step("finish", do_finish)
            await self._store_call(
                deployments.finish(store, deployment_id, "succeeded", None)
            )
        except (StepFailed, OpsError) as failure:
            reason = (
                failure.detail if isinstance(failure, StepFailed) else failure.message
            )
            where = failure.step if isinstance(failure, StepFailed) else "start"
            status, error = await self._after_failure(
                step, switched, kept_previous, previous, where, reason, bool(migrated)
            )
            await self._finish_quietly(store, deployment_id, status, error)
        except Exception as err:  # noqa: BLE001 - never leave the lock taken
            await self._finish_quietly(
                store,
                deployment_id,
                "failed",
                f"internal error: {type(err).__name__}: {err}",
            )

    async def _after_failure(
        self,
        step: Callable[[str, Callable[[], Awaitable[str]]], Awaitable[None]],
        switched: list[str],
        kept_previous: list[str],
        previous: str | None,
        where: str,
        reason: str,
        migrated: bool,
    ) -> tuple[str, str]:
        """Puts the previous version back if the new one was started."""
        error = f"{where} failed: {reason}"
        if migrated:
            error += " The new migrations stay in the database."
        if not switched:
            return (
                "failed",
                error + " Nothing was switched; the previous version kept running.",
            )

        failing_logs = ""
        if "backend" in switched:
            try:
                tail = await self.docker.logs(
                    staging.SERVICES["backend"].container, tail=15
                )
                failing_logs = self.scrub(tail).strip()[-1200:]
            except DockerError:
                failing_logs = ""

        async def do_revert() -> str:
            for name in reversed(switched):
                spec = staging.SERVICES[name]
                await self.docker.remove(spec.container, force=True)
                if name in kept_previous:
                    await self.docker.rename(
                        spec.container + staging.PREVIOUS, spec.container
                    )
                    await self.docker.start(spec.container)
            if not kept_previous:
                raise StepFailed("revert", "there was no previous version to put back")
            waited = await self._wait_ready()
            back = f"{short(previous)} is back and answering after {waited} s"
            if migrated:
                back += " (the database keeps the new migrations)"
            if failing_logs:
                back += f". The failing backend's last log lines:\n{failing_logs}"
            return back

        try:
            await step("revert", do_revert)
        except StepFailed as failure:
            return "failed", f"{error} The revert failed too: {failure.detail}"
        return "reverted", error

    async def _finish_quietly(
        self, store: Store, deployment_id: int, status: str, error: str
    ) -> None:
        try:
            await deployments.finish(store, deployment_id, status, error[:2000])
        except StoreError:
            logging.error("Couldn't record the end of deployment #%s", deployment_id)

    async def _job(
        self, deployment_id: int, sha: str, job: str, cmd: list[str], env: list[str]
    ) -> tuple[int, str, int]:
        """Runs a one-off container of the new backend image.

        Returns (exit code, the log's last 1500 characters, how many migrations
        Alembic says it applied: one "Running upgrade" line each).
        """
        name = f"lmops-staging-job-{deployment_id}-{job}"
        await self.docker.remove(name, force=True)
        await self.docker.create(
            name,
            staging.job_config(
                self.image("backend", sha), cmd, env, sha, deployment_id, job
            ),
        )
        try:
            await self.docker.start(name)
            code = await self.docker.wait(name, JOB_TIMEOUT_S)
            logs = self.scrub(await self.docker.logs(name, tail=JOB_LOG_LINES))
            return code, logs.strip()[-1500:], logs.count("Running upgrade")
        finally:
            try:
                await self.docker.remove(name, force=True)
            except DockerError:
                pass

    async def _borrower_count(self) -> int:
        code, out, err = await self.docker.exec(
            staging.DATABASE,
            [
                "psql",
                "-U",
                staging.DATABASE_USER,
                "-d",
                staging.DATABASE_NAME,
                "-tAc",
                "SELECT count(*) FROM borrowers",
            ],
        )
        if code != 0:
            raise StepFailed("seed", f"couldn't count borrowers: {err.strip()[-200:]}")
        return int(out.strip() or 0)

    async def _wait_ready(self) -> int:
        """Seconds until backend /ready and frontend /login both answer 200."""
        timeout = self.settings.ready_timeout_s
        waited = 0.0
        last = ""
        while waited <= timeout:
            backend = await self._check(
                "backend /ready", f"{self.settings.api_url}/ready"
            )
            frontend = await self._check(
                "frontend /login", f"{self.settings.frontend_url}/login"
            )
            if backend.ok and frontend.ok:
                return int(waited)
            last = (
                f"backend /ready: {backend.detail}; frontend /login: {frontend.detail}"
            )
            await self._sleep(self._poll_s)
            waited += self._poll_s
        raise StepFailed("ready", f"not ready after {timeout} s ({last})")
