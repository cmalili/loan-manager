# Infrastructure

Infrastructure and local environment support files live here.

- `postgres/` is reserved for local PostgreSQL bootstrap assets.
- `production.env.example` documents the environment variables expected by the
  self-hosted production Compose file. Copy it to `production.env` on the
  deployment host and keep the real file out of git.
