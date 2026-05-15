# Deployment Notes

Loan Manager is not deployment-ready as a managed production service yet. These
notes capture the minimum deployment shape expected for the current FastAPI,
PostgreSQL, and Next.js split.

## Required Services

- PostgreSQL database with regular backups.
- FastAPI backend process running `app.main:app`.
- Next.js frontend process or static hosting for the built application.
- HTTPS terminator or reverse proxy in front of both services.

The repository includes Dockerfiles for the FastAPI backend and Next.js
frontend. They are suitable for MVP packaging and local release rehearsals, but
production deployment still needs secrets, logging, backups, and an automated
release pipeline.

## Required Environment

Backend:

```text
DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST:5432/loan_manager
AUTH_SECRET_KEY=<strong random secret>
ACCESS_TOKEN_EXPIRE_MINUTES=60
CORS_ALLOWED_ORIGINS=https://loan-manager.example.internal
```

Frontend:

```text
NEXT_PUBLIC_API_BASE_URL=https://loan-manager-api.example.internal/api/v1
```

## Release Checklist

1. Run backend unit tests, lint checks, and format checks.
2. Run PostgreSQL integration tests against a disposable database.
3. Run frontend typecheck, lint, format check, and production build.
4. Apply Alembic migrations with `alembic upgrade head`.
5. Verify one admin user exists and inactive/default credentials are not present.
6. Verify `CORS_ALLOWED_ORIGINS` lists only trusted frontend origins.
7. Verify database backups and restore procedures.
8. Run the MVP release rehearsal in `docs/mvp-release-candidate.md`.

## Migration Policy

Migrations must be reviewed before applying in production. Do not drop financial
tables, payment allocations, audit logs, or repayment schedule data without an
explicit data-retention decision.

## Current Gaps

- Frontend `npm audit --omit=dev` reports Next.js advisories that require a
  planned framework upgrade before production deployment.
- No secrets manager integration is defined.
- No centralized logging or metrics are configured.
- No automated deployment pipeline is configured.
