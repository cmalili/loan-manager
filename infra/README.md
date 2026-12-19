# Infrastructure

Infrastructure and local environment support files live here.

- `postgres/` is reserved for local PostgreSQL bootstrap assets.
- `production.env.example` documents the environment variables expected by the
  self-hosted production Compose file. Copy it to `production.env` on the
  deployment host and keep the real file out of git.
- `terraform/` holds the ops layer's infrastructure as code (docs/ops/platform.md):
  `platform/` (the ops store and staging's database under lmops's rootless
  Docker), `governance/` (the GitHub settings that govern the agents, applied
  by Christopher only) and `backup-state.sh` (state backups before applies).
