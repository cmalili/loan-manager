# MVP Release Candidate Runbook

This runbook is for a disposable MVP release rehearsal. It should prove that a
fresh environment can run migrations, create the first admin user, and complete
the core staff workflow.

## Dockerfiles To Inspect

Backend: [`backend/Dockerfile`](/home/cmalili/loan-manager/backend/Dockerfile)

- Uses `python:3.12-slim`.
- Installs `backend/requirements.txt` before copying application code so Docker
  can cache dependency installation.
- Copies Alembic migrations, app code, and operational scripts.
- Starts FastAPI with `uvicorn`.
- Does not run migrations automatically. Migration timing stays explicit.

Frontend: [`frontend/Dockerfile`](/home/cmalili/loan-manager/frontend/Dockerfile)

- Uses a three-stage build: dependencies, builder, runtime.
- Installs packages with `npm ci` from the lockfile.
- Builds Next.js with `output: "standalone"`.
- Copies only the standalone server, static assets, and public files into the
  final image.
- Bakes `NEXT_PUBLIC_API_BASE_URL` into browser JavaScript at build time.

The `.dockerignore` files keep local caches, secrets, test folders, and build
artifacts out of Docker build contexts.

## Clean Database Rehearsal

Use a separate Compose project name and host Postgres port so this rehearsal does
not collide with normal local development.

```bash
export COMPOSE_PROJECT_NAME=loan-manager-rc
export POSTGRES_PORT=55433
export AUTH_SECRET_KEY="$(openssl rand -hex 32)"
export NEXT_PUBLIC_API_BASE_URL=http://localhost:8000/api/v1
```

Build the images:

```bash
docker compose build
```

Start PostgreSQL:

```bash
docker compose up -d postgres
```

Run migrations explicitly:

```bash
docker compose run --rm backend alembic upgrade head
```

Create the first admin user:

```bash
read -rsp "Admin password: " ADMIN_PASSWORD
echo
export ADMIN_PASSWORD
export ADMIN_EMAIL=admin@example.com
export ADMIN_FULL_NAME="Local Admin"
docker compose run --rm \
  -e ADMIN_EMAIL \
  -e ADMIN_PASSWORD \
  -e ADMIN_FULL_NAME \
  backend python scripts/create_admin.py
unset ADMIN_PASSWORD
```

Start the app:

```bash
docker compose up -d backend frontend
```

Open:

- Frontend: `http://localhost:3000`
- Backend health check: `http://localhost:8000/health`
- Backend readiness check: `http://localhost:8000/ready`

## MVP Acceptance Checklist

- Admin can sign in.
- Admin can create and edit a borrower.
- Admin can create an active loan.
- The app rejects a second active loan for the same borrower.
- The generated schedule shows the expected installment count and interest.
- Admin can record a payment.
- Payment allocation follows the required order.
- Overpayment is rejected.
- Dashboard summary loads.
- Recent payments table shows the recorded payment.
- Overdue page loads for the selected as-of date.
- Audit logs are created for important state changes.
- Mobile viewport does not show body-level horizontal overflow.

## Cleanup

This removes the disposable rehearsal containers and database volume for the
selected Compose project.

```bash
docker compose down -v
unset COMPOSE_PROJECT_NAME POSTGRES_PORT AUTH_SECRET_KEY NEXT_PUBLIC_API_BASE_URL
```
