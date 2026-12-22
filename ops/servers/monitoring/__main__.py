"""Run the `monitoring` server:  python -m ops.servers.monitoring --env-file ~/.config/lm-ops/monitoring.env

--check validates the settings, then reaches Prometheus, the incidents
repository (as lm-ops-monitoring, with its read and write tokens), ntfy's
health check and the ops store, without starting the server. It sends no
notification and opens no incident.
"""

from __future__ import annotations

import sys
from typing import Any

from ops.common.errors import OpsError
from ops.common.github import GitHubClient
from ops.common.ntfy import NtfyClient
from ops.common.prometheus import PrometheusClient
from ops.common.serve import github_auth, run_server
from ops.common.store import Store, StoreError
from ops.servers.monitoring.config import (
    INCIDENT_PERMISSIONS,
    MonitoringSettings,
    load_settings,
    read_topic,
)
from ops.servers.monitoring.incidents import IncidentRepo
from ops.servers.monitoring.server import build_server
from ops.servers.monitoring.service import MonitoringService


def make_service(
    settings: MonitoringSettings, *, store: Store | None = None, policy: Any = None
) -> MonitoringService:
    github = GitHubClient(
        settings.incidents_repo,
        github_auth(settings, INCIDENT_PERMISSIONS, repo=settings.incidents_repo),
    )
    token = (
        settings.ntfy_token_file.read_text(encoding="utf-8").strip()
        if settings.ntfy_token_file
        else None
    )
    return MonitoringService(
        settings,
        prometheus=PrometheusClient(settings.prometheus_url),
        incidents=IncidentRepo(github, bot_login=settings.bot_login),
        ntfy=NtfyClient(
            settings.ntfy_url, read_topic(settings.ntfy_topic_file), token=token
        ),
        store=store
        if store is not None
        else (Store(settings.store) if settings.store else None),
        policy=policy,
    )


async def check(settings: MonitoringSettings) -> int:
    service = make_service(settings)
    problems = 0

    def fail(what: str, err: Exception) -> None:
        nonlocal problems
        problems += 1
        fix = getattr(err, "remediation", "")
        print(
            f"{what}: FAILED. {getattr(err, 'message', err)}"
            + (f"\nFix: {fix}" if fix else ""),
            file=sys.stderr,
        )

    try:
        try:
            info = await service.prometheus.build_info()
            groups = await service.prometheus.alert_rules()
            alerts = await service.prometheus.alerts()
            rules = [r for g in groups for r in g.get("rules") or []]
            broken = [r for r in rules if r.get("health") == "err"]
            firing = sum(1 for a in alerts if a.get("state") == "firing")
            print(
                f"Prometheus: OK. {info.get('version', '?')} at {settings.prometheus_url}; "
                f"{len(rules)} alert rules ({len(broken)} can't be evaluated); "
                f"{firing} firing, {len(alerts) - firing} pending."
            )
        except OpsError as err:
            fail("Prometheus", err)
        try:
            github = service.incident_repo.github
            await github.verify_scope("read")
            await github.verify_scope("write")
            repo = await github.get_json(f"/repos/{settings.incidents_repo}")
            open_now = await service.incident_repo.open_incidents()
            private = bool(repo.get("private"))
            print(
                f"GitHub ({github.auth.kind}): OK. {settings.incidents_repo} is "
                f"{'private' if private else 'PUBLIC'}; {len(open_now)} open incident(s)."
            )
            if not private:
                problems += 1
                print(
                    f"Incidents repository: FAILED. {settings.incidents_repo} must be private "
                    "(design D10).\nFix: its Settings > General > Danger Zone > Change "
                    "visibility > Make private.",
                    file=sys.stderr,
                )
        except OpsError as err:
            fail("GitHub", err)
        if await service.ntfy.healthy():
            print(
                f"ntfy: OK at {settings.ntfy_url}; topic from {settings.ntfy_topic_file} "
                "(readable only by you). Nothing was sent."
            )
        else:
            problems += 1
            print(
                f"ntfy: FAILED. {settings.ntfy_url}/v1/health didn't answer healthy.",
                file=sys.stderr,
            )
        if service.store is None:
            print("Ops store: NOT SET UP (notifications need it).", file=sys.stderr)
            problems += 1
        else:
            try:
                await service.store.require_schema()
                async with service.store.transaction() as cur:
                    await cur.execute(
                        "SELECT count(*) AS n FROM notifications"
                        " WHERE sent_at > now() - interval '1 day'"
                    )
                    row = await cur.fetchone()
                print(
                    f"Ops store: OK. {row['n'] if row else 0} notification(s) in the last day."
                )
            except StoreError as err:
                fail("Ops store", err)
        return 1 if problems else 0
    finally:
        await service.aclose()


def build(settings: MonitoringSettings, **access: Any) -> object:
    guard = access.get("guard")
    service = make_service(
        settings,
        store=guard.store if guard is not None else None,
        policy=access.get("policy"),
    )
    return build_server(service, **access)


def main(argv: list[str] | None = None) -> int:
    return run_server(
        argv,
        name="monitoring",
        description=__doc__.split("\n\n")[0],
        load_settings=load_settings,
        check=check,
        build=build,
    )


if __name__ == "__main__":
    raise SystemExit(main())
