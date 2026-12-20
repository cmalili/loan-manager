# Backend

FastAPI backend for the internal Loan Manager system.

## Structure

- `app/api/` contains route handlers and dependency wiring.
- `app/core/` contains settings and security helpers.
- `app/db/` contains database session setup.
- `app/models/` contains SQLAlchemy ORM models.
- `app/schemas/` contains Pydantic request and response schemas.
- `app/services/` contains business workflows and financial rules.
- `alembic/` contains PostgreSQL migrations.
- `tests/` contains unit tests.

Keep business logic in `app/services/`; route handlers should stay thin.

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock
cp .env.example .env
# Edit .env before sourcing it.
set -a
source .env
set +a
```

`requirements.txt` (runtime) and `requirements-dev.txt` (tests and lint) list the
direct dependencies. The `.lock` files pin every package, direct or not, with its
hash; CI and the Docker image install from them. After changing a dependency,
regenerate both locks (from this directory, with [uv](https://docs.astral.sh/uv/)):

```bash
uv pip compile requirements.txt --python-version 3.12 --universal --generate-hashes -o requirements.lock
uv pip compile requirements-dev.txt --python-version 3.12 --universal --generate-hashes -o requirements-dev.lock
```

Set `DATABASE_URL` to a PostgreSQL database, then run:

```bash
alembic upgrade head
uvicorn app.main:app --reload
```

Create the first admin user after migrations:

```bash
ADMIN_EMAIL=admin@example.com ADMIN_PASSWORD='change-this-password' \
  python3 scripts/create_admin.py --full-name "Local Admin"
```

Metrics: with `METRICS_PORT` set, the app serves Prometheus metrics at `/metrics` on that port, never on the API's port (which answers 404 there). It listens on 127.0.0.1 unless `METRICS_ADDR` names another address. The counters and the latency histogram are labelled by route template (`/api/v1/borrowers/{borrower_id}`), never by the raw path, so no ID reaches a metric. Staging sets both variables inside its container, and the ops layer's Prometheus scrapes it ([docs/ops/monitoring.md](../docs/ops/monitoring.md)). Unset, nothing is served.

Staging only: `scripts/seed_staging.py` fills an empty database with fake borrowers, loans and payments (all named "(fake)", phone numbers in the 555-01xx range), recorded by the user named in `SEED_USER_EMAIL`, which must be an active admin. It refuses to run unless `APP_ENV=staging`, and adds nothing if any borrower exists. The ops layer's `containers` server runs it after migrations ([docs/ops/containers.md](../docs/ops/containers.md)).

Run tests with:

```bash
python3 -m unittest discover -s tests/unit -v
```

Run lint and format checks with:

```bash
python3 -m ruff check app tests scripts
python3 -m ruff format --check app tests scripts
```
