# Deployment Notes

Loan Manager can be deployed as a self-hosted MVP Compose stack. It is still not
a fully managed production platform: the deployment operator remains responsible
for HTTPS, secrets handling, backups, logging, monitoring, and release
automation.

Use `docker-compose.yml` for local development and release rehearsals. Use
`docker-compose.production.yml` with `infra/production.env` for a stricter
self-hosted deployment shape.

## Required Services

- PostgreSQL database with regular backups.
- FastAPI backend process running `app.main:app`.
- Next.js frontend process or static hosting for the built application.
- HTTPS terminator or reverse proxy in front of both services.

The backend exposes `/health` for process liveness and `/ready` for database
readiness. Production health checks should use `/ready`.

## Required Environment

Backend:

```text
APP_ENV=production
DATABASE_URL=postgresql+psycopg://USER:PASSWORD@HOST:5432/loan_manager
AUTH_SECRET_KEY=<strong random secret>
ACCESS_TOKEN_EXPIRE_MINUTES=60
CORS_ALLOWED_ORIGINS=https://loan-manager.example.internal
```

Frontend:

```text
NEXT_PUBLIC_API_BASE_URL=https://loan-manager-api.example.internal/api/v1
```

`AUTH_SECRET_KEY` must be at least 32 characters in production. Production CORS
origins must be HTTPS non-local origins and must not include `*`.

Optional: `METRICS_PORT` serves Prometheus metrics on a port of their own, on
127.0.0.1 unless `METRICS_ADDR` says otherwise. Never publish that port to the
internet or route it through the public proxy: only Prometheus should reach it.

`NEXT_PUBLIC_API_BASE_URL` is baked into the frontend JavaScript at build time.
Rebuild the frontend image if that URL changes.

## Self-Hosted Compose Deployment

Prepare an environment file on the deployment host:

```bash
cp infra/production.env.example infra/production.env
openssl rand -hex 32
```

Edit `infra/production.env` with real secrets, trusted HTTPS origins, and the
public API URL served by the reverse proxy. If the database password contains
URL-reserved characters, URL-encode it in `DATABASE_URL`.

Build and start the database:

```bash
docker compose --env-file infra/production.env -f docker-compose.production.yml build
docker compose --env-file infra/production.env -f docker-compose.production.yml up -d postgres
```

Run migrations explicitly:

```bash
docker compose --env-file infra/production.env -f docker-compose.production.yml run --rm backend alembic upgrade head
```

Create the first admin user:

```bash
read -rsp "Admin password: " ADMIN_PASSWORD
echo
export ADMIN_PASSWORD
export ADMIN_EMAIL=admin@example.com
export ADMIN_FULL_NAME="Production Admin"
docker compose --env-file infra/production.env -f docker-compose.production.yml run --rm \
  -e ADMIN_EMAIL \
  -e ADMIN_PASSWORD \
  -e ADMIN_FULL_NAME \
  backend python scripts/create_admin.py
unset ADMIN_PASSWORD
```

Start the application:

```bash
docker compose --env-file infra/production.env -f docker-compose.production.yml up -d backend frontend
docker compose --env-file infra/production.env -f docker-compose.production.yml ps
```

Verify:

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/ready
```

The production Compose file binds backend and frontend ports to `127.0.0.1` by
default. Put an HTTPS reverse proxy in front of those ports and route the public
frontend and API origins listed in `infra/production.env`.

## Release Checklist

1. Run backend unit tests, lint checks, and format checks.
2. Run PostgreSQL integration tests against a disposable database.
3. Run frontend typecheck, lint, format check, and production build.
4. Run `npm audit --omit=dev` for production frontend dependencies.
5. Apply Alembic migrations with `alembic upgrade head`.
6. Verify one admin user exists and inactive/default credentials are not present.
7. Verify `CORS_ALLOWED_ORIGINS` lists only trusted frontend origins.
8. Verify database backups and restore procedures.
9. Run the MVP release rehearsal in `docs/mvp-release-candidate.md`.

## Migration Policy

Migrations must be reviewed before applying in production. Do not drop financial
tables, payment allocations, audit logs, or repayment schedule data without an
explicit data-retention decision.

## Current Gaps

- No secrets manager integration is defined.
- No centralized logging is configured, and production has no monitoring. The backend can serve metrics (`METRICS_PORT`); only staging is scraped, by the ops layer's Prometheus (`docs/ops/monitoring.md`).
- No automated deployment pipeline is configured.
- Backup automation and restore drills are not yet codified.
