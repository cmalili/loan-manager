"""FastAPI application entry point."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.router import api_router
from app.core.config import settings
from app.core.metrics import record_request, serve_metrics
from app.db.session import engine


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Start the metrics endpoint when METRICS_PORT is set."""

    serve_metrics(settings.metrics_port, settings.metrics_addr)
    yield


def create_application() -> FastAPI:
    """Create and configure the FastAPI application."""

    app = FastAPI(
        title="Loan Manager API",
        version="0.1.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_allowed_origins),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Added last, so it runs first and times everything inside, CORS included.
    app.middleware("http")(record_request)

    @app.get("/health", tags=["health"])
    def health_check() -> dict[str, str]:
        """Basic health-check endpoint."""

        return {"status": "ok"}

    @app.get("/ready", tags=["health"])
    def readiness_check() -> dict[str, str]:
        """Readiness check that verifies database connectivity."""

        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database is not ready",
            ) from exc
        return {"status": "ready"}

    app.include_router(api_router, prefix="/api/v1")
    return app


app = create_application()
