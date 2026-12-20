"""Application configuration."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass

DEVELOPMENT_AUTH_SECRET = "dev-auth-secret-change-me"
LOCAL_COMPOSE_AUTH_SECRET = "local-dev-secret-change-me"
PLACEHOLDER_AUTH_SECRETS = {
    DEVELOPMENT_AUTH_SECRET,
    LOCAL_COMPOSE_AUTH_SECRET,
    "change-me",
}


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings used by application infrastructure."""

    app_env: str
    auth_secret_key: str
    access_token_expire_minutes: int = 60
    cors_allowed_origins: tuple[str, ...] = (
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    )
    # Port for Prometheus metrics, separate from the API's (app/core/metrics.py).
    # None: no metrics endpoint. The address defaults to loopback.
    metrics_port: int | None = None
    metrics_addr: str = "127.0.0.1"

    @property
    def is_production(self) -> bool:
        """Return whether the application is running in production mode."""

        return self.app_env == "production"


def _parse_csv(value: str) -> tuple[str, ...]:
    """Parse a comma-separated environment value into non-empty strings."""

    return tuple(item.strip() for item in value.split(",") if item.strip())


def _validate_production_settings(
    *,
    auth_secret_key: str | None,
    cors_allowed_origins: tuple[str, ...],
) -> None:
    """Fail fast on unsafe production settings."""

    if not auth_secret_key:
        raise RuntimeError("AUTH_SECRET_KEY is required when APP_ENV=production")

    normalized_secret = auth_secret_key.lower()
    if (
        auth_secret_key in PLACEHOLDER_AUTH_SECRETS
        or "change" in normalized_secret
        or "replace" in normalized_secret
    ):
        raise RuntimeError("AUTH_SECRET_KEY must not use a development placeholder")

    if len(auth_secret_key) < 32:
        raise RuntimeError("AUTH_SECRET_KEY must be at least 32 characters long")

    if not cors_allowed_origins:
        raise RuntimeError("CORS_ALLOWED_ORIGINS is required when APP_ENV=production")

    if "*" in cors_allowed_origins:
        raise RuntimeError("CORS_ALLOWED_ORIGINS must not include '*' in production")

    insecure_origins = tuple(
        origin
        for origin in cors_allowed_origins
        if origin.startswith("http://")
        or origin.startswith("https://localhost")
        or origin.startswith("https://127.0.0.1")
    )
    if insecure_origins:
        raise RuntimeError(
            "CORS_ALLOWED_ORIGINS must contain only HTTPS non-local origins "
            "when APP_ENV=production"
        )


def _parse_metrics_port(value: str | None) -> int | None:
    """METRICS_PORT: empty or unset means off; otherwise a port from 1024."""

    if value is None or not value.strip():
        return None
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1024 <= port <= 65535:
        raise RuntimeError("METRICS_PORT must be a port number from 1024 to 65535")
    return port


def _parse_metrics_addr(value: str | None) -> str:
    """METRICS_ADDR: an IP address to listen on; 127.0.0.1 unless set."""

    if value is None or not value.strip():
        return "127.0.0.1"
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError as exc:
        raise RuntimeError("METRICS_ADDR must be an IP address") from exc


def get_settings() -> Settings:
    """Build settings from environment variables."""

    app_env = os.getenv("APP_ENV", "development").strip().lower()
    secret = os.getenv("AUTH_SECRET_KEY")
    expires_in = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
    cors_origins = _parse_csv(
        os.getenv(
            "CORS_ALLOWED_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000",
        )
    )
    if app_env == "production":
        _validate_production_settings(
            auth_secret_key=secret,
            cors_allowed_origins=cors_origins,
        )

    return Settings(
        app_env=app_env,
        auth_secret_key=secret or DEVELOPMENT_AUTH_SECRET,
        access_token_expire_minutes=expires_in,
        cors_allowed_origins=cors_origins,
        metrics_port=_parse_metrics_port(os.getenv("METRICS_PORT")),
        metrics_addr=_parse_metrics_addr(os.getenv("METRICS_ADDR")),
    )


settings = get_settings()
