# Git conventions

How changes reach `master` in this repository. The `git` MCP server serves this page to agents (`git://docs/conventions`), and the design sets out why ([`design.md`](design.md), section 4.3).

## Branches

| Prefix | For | Merged by |
|---|---|---|
| `feat/` | New features | Squash |
| `fix/` | Bug fixes | Squash |
| `docs/` | Documentation only | Squash |
| `chore/` | Build, CI, dependencies, tooling | Squash |
| `hotfix/` | An urgent fix to what's deployed | Merge commit |
| `release/` | Preparing a release | Merge commit |
| `test/` | Demos and experiments (for example the item 5 failure branches) | Never merged; delete when done |

Shared branches are never rebased or force-pushed after someone else has built on them. Start each branch from an up-to-date `master`, after the previous pull request has merged.

Agents work through the `git` server's Git operations ([`git-operations.md`](git-operations.md), item 14a), which keep these rules for them: branch names are checked, an agent writes only to the branches it created, never to the merge gate's files, and `merge_pr` picks the strategy in the table (`test/` branches are never merged). Deleting branches needs Christopher's approval of the exact list.

## Commits

Conventional Commits, as the history shows: `type(scope): summary`, for example `feat(ops): ...`, `fix(ops): ...`, `docs(ops): ...`, `ci: ...`, `test(ci): ...`. Say why in the body when it isn't obvious. A squash merge keeps the pull request's title, with its number, as the commit on `master`.

## Pull requests

- One coherent change per pull request; the description says what changed, why, how it was tested and what remains.
- Required checks before merging (branch protection on `master`): **Security scanners** and **No ai-flagged label**, plus the CI jobs.
- **Security scanners** is the merge gate: gitleaks (secrets in the change's commits), bandit (Python security rules), pip-audit and npm audit (known vulnerabilities in the locked dependencies), and the project rules below. A scanner that can't run fails the gate.
- The PR review agent (`pr-review-agent`) posts one review per head commit, always as a comment. It can add the `ai-flagged` label, which fails **No ai-flagged label** until a maintainer reviews the pull request and removes the label. It never approves or merges, and no tool removes the label.
- Changes to the gate itself (`.github/workflows/`, `ops/scanners/`, `ops/policy.yaml`) always need a person's review: CI runs a pull request's own copy of those files.

## Project rules

Checked on every pull request (`ops/scanners/rules.py`; the server lists them at `git://rules`). Errors fail the gate; warnings are for the reviewer.

| Rule | Severity | Meaning |
|---|---|---|
| `money-float` | error | A float on a line about money; use `Decimal` (Python) and `NUMERIC` (PostgreSQL) |
| `destructive-migration` | error | A migration's `upgrade()` drops or empties a financial table, payment allocations, audit logs or schedule data, which the migration policy forbids without a data-retention decision |
| `float-in-money-module` | warning | Any other float in a model, schema or service |
| `migration-drops-data` | warning | A migration drops another table, a column or a constraint |
| `model-without-migration` | warning | Models changed without a new Alembic migration |
| `sensitive-without-tests` | warning | Payment allocation, money arithmetic, schedules, overdue detection, audit history or auth changed without a test change |
| `gate-change` | warning | The change edits the merge gate itself |
| `scan-exception` | warning | The change silences a scanner on a line (`gitleaks:allow`, `nosec`) |
| `unreadable-migration` | warning | A migration couldn't be parsed, so it wasn't checked |
| `state-change-without-audit` | warning | A service function sets a field on a stored record (a status, an amount), adds or deletes records, or runs an SQL update, and neither it nor the functions in the same file that call it record an audit entry (`record_audit_log`). Business rules 13.1 |

A test value that looks like a secret can be marked with a `gitleaks:allow` comment on its line. The `scan-exception` rule then points it out to the reviewer.
