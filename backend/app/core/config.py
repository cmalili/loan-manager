"""Application configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings used by application infrastructure."""

    auth_secret_key: str
    access_token_expire_minutes: int = 60
    cors_allowed_origins: tuple[str, ...] = (
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    )


def _parse_csv(value: str) -> tuple[str, ...]:
    """Parse a comma-separated environment value into non-empty strings."""

    return tuple(item.strip() for item in value.split(",") if item.strip())


def get_settings() -> Settings:
    """Build settings from environment variables."""

    secret = os.getenv("AUTH_SECRET_KEY", "dev-auth-secret-change-me")
    expires_in = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "60"))
    cors_origins = _parse_csv(
        os.getenv(
            "CORS_ALLOWED_ORIGINS",
            "http://localhost:3000,http://127.0.0.1:3000",
        )
    )
    return Settings(
        auth_secret_key=secret,
        access_token_expire_minutes=expires_in,
        cors_allowed_origins=cors_origins,
    )


settings = get_settings()
