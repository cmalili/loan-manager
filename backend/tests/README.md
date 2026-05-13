# Backend Tests

Unit tests are under `tests/unit`.

Run them from `backend/` with:

```bash
python3 -m unittest discover -s tests/unit -v
```

Integration tests are under `tests/integration` and require a real PostgreSQL
database. They are skipped unless `LOAN_MANAGER_INTEGRATION_DATABASE_URL` is
set.

```bash
LOAN_MANAGER_INTEGRATION_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:5433/loan_manager \
python3 -m unittest discover -s tests/integration -v
```
