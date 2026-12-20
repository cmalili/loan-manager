"""What staging is made of, as the containers server sees it (item 10).

Terraform owns the network and the database (infra/terraform/platform, item 9).
This server owns the app services: one backend and one frontend container,
each labelled with the commit it runs and the deployment that started it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

NETWORK = "lmops-staging"
DATABASE = "lmops-staging-db"
DATABASE_HOST = "postgres"  # its alias on lmops-staging (item 9)
METRICS_PORT = 9100  # the backend's Prometheus metrics, inside lmops-staging only
DATABASE_NAME = DATABASE_USER = "loan_manager"
PREVIOUS = "-previous"  # the last version, kept stopped until a deploy succeeds

LABEL_SERVICE = "lmops.service"
LABEL_SHA = "lmops.sha"
LABEL_DEPLOYMENT = "lmops.deployment"
LABEL_JOB = "lmops.job"
LABEL_MANAGED = "lmops.managed-by"
MANAGED_BY = "containers-server"

_NS = 1_000_000_000  # Docker's healthcheck durations are in nanoseconds


@dataclass(frozen=True)
class AppService:
    name: str
    container: str
    port: int
    host_port: int
    healthcheck: tuple[str, ...]


SERVICES = {
    "backend": AppService(
        "backend",
        "lmops-staging-backend",
        8000,
        18000,
        (
            "CMD",
            "python",
            "-c",
            "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3)",
        ),
    ),
    "frontend": AppService(
        "frontend",
        "lmops-staging-frontend",
        3000,
        13000,
        (
            "CMD",
            "node",
            "-e",
            "fetch('http://127.0.0.1:3000/login').then((r) => process.exit(r.ok ? 0 : 1)).catch(() => process.exit(1))",
        ),
    ),
}


@dataclass(frozen=True)
class StagingSecrets:
    """Read from lmops's files when needed; never logged or returned."""

    db_password: str
    auth_secret: str
    smoke_password: str


def database_url(secrets: StagingSecrets) -> str:
    return (
        f"postgresql+psycopg://{DATABASE_USER}:{secrets.db_password}"
        f"@{DATABASE_HOST}:5432/{DATABASE_NAME}"
    )


def backend_env(secrets: StagingSecrets) -> list[str]:
    """Staging is not production: APP_ENV=staging allows its http://localhost
    origin, which production mode refuses (backend/app/core/config.py)."""
    return [
        "APP_ENV=staging",
        f"DATABASE_URL={database_url(secrets)}",
        f"AUTH_SECRET_KEY={secrets.auth_secret}",
        "ACCESS_TOKEN_EXPIRE_MINUTES=60",
        "CORS_ALLOWED_ORIGINS=http://localhost:13000,http://127.0.0.1:13000",
        # Prometheus scrapes backend:9100 over lmops-staging (item 11a): on all
        # of the container's interfaces, but the port is never published, and
        # the API's own port never serves metrics.
        f"METRICS_PORT={METRICS_PORT}",
        "METRICS_ADDR=0.0.0.0",
    ]


def _labels(sha: str, deployment_id: int, **extra: str) -> dict[str, str]:
    return {
        LABEL_MANAGED: MANAGED_BY,
        LABEL_SHA: sha,
        LABEL_DEPLOYMENT: str(deployment_id),
        **extra,
    }


def _log_config() -> dict[str, Any]:
    return {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}}


def service_config(
    service: AppService, image: str, sha: str, deployment_id: int, env: list[str]
) -> dict[str, Any]:
    """The Docker create body for an app service, listening on 127.0.0.1 only."""
    port = f"{service.port}/tcp"
    return {
        "Image": image,
        "Env": env,
        "Labels": _labels(sha, deployment_id, **{LABEL_SERVICE: service.name}),
        "ExposedPorts": {port: {}},
        "Healthcheck": {
            "Test": list(service.healthcheck),
            "Interval": 10 * _NS,
            "Timeout": 5 * _NS,
            "Retries": 6,
            "StartPeriod": 10 * _NS,
        },
        "HostConfig": {
            "PortBindings": {
                port: [{"HostIp": "127.0.0.1", "HostPort": str(service.host_port)}]
            },
            "RestartPolicy": {"Name": "unless-stopped"},
            "NetworkMode": NETWORK,
            "LogConfig": _log_config(),
        },
        "NetworkingConfig": {"EndpointsConfig": {NETWORK: {"Aliases": [service.name]}}},
    }


def job_config(
    image: str, cmd: list[str], env: list[str], sha: str, deployment_id: int, job: str
) -> dict[str, Any]:
    """A one-off container on the staging network: migrations, the seed."""
    return {
        "Image": image,
        "Cmd": cmd,
        "Env": env,
        "Labels": _labels(sha, deployment_id, **{LABEL_JOB: job}),
        "HostConfig": {"NetworkMode": NETWORK, "LogConfig": _log_config()},
    }
