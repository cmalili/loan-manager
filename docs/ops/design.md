# Loan Manager Ops: system design

Status: in use; each build item updates it. Owner: Christopher Malili. Last updated: 2026-12-21 (item 12a).

This document designs an AI-operable DevOps layer for Loan Manager: AI agents that run the delivery pipeline and a staging environment through Model Context Protocol (MCP) servers, under human approval. It closes several gaps listed in [`docs/deployment.md`](../deployment.md) (no automated deployment pipeline, no centralized metrics, backups and restore drills not codified) and applies the practices of an MCP-for-DevOps course in a small, real setting.

Each build item updates this document when it changes the design.

## 1. Scope

In scope:

- CI on GitHub Actions; images in GitHub Container Registry (GHCR).
- A staging environment on Christopher's laptop, holding fake data only.
- Five MCP servers and four AI agents that review, deploy, monitor and respond to incidents for staging.
- Christopher's approval for every risky action.

Out of scope:

- Production hosting and real borrower data. Production stays the manual, documented process in `docs/deployment.md` until a host is chosen.
- Anything that touches loan decisions. The agents operate infrastructure only; AI underwriting stays out of scope, as `AGENTS.md` says.
- Changes to the core financial rules.

## 2. Architecture

```mermaid
flowchart LR
    CM["Christopher<br/>(only approver)"]
    CON["Claude app<br/>operator-console"]
    EXT["ntfy, Healthchecks,<br/>model API"]

    subgraph GH["GitHub (cloud)"]
        GHA["Actions CI<br/>hosted runners"]
        REPO["loan-manager repo<br/>PRs, branches, tags"]
        ENV["staging-approval<br/>environment"]
        GHCR["GHCR images<br/>tagged by commit"]
        INC["loan-manager-incidents<br/>private repo"]
    end

    subgraph LAP["Laptop: user lmops, rootless Docker"]
        Q["Event queue<br/>and ops store"]
        subgraph AG["Agents"]
            MA["monitoring-agent-staging"]
            DA["deployment-agent-staging"]
            IA["incident-agent-staging"]
            PA["pr-review-agent"]
        end
        subgraph SV["MCP servers"]
            S1["cicd"]
            S2["git"]
            S3["monitoring"]
            S4["containers"]
            S5["iac"]
        end
        STG["Staging<br/>Postgres, backend, frontend"]
        OBS["Prometheus, Grafana"]
        TF["Terraform<br/>platform state"]
    end

    REPO -->|webhooks| Q
    OBS -->|alert changes| Q
    Q -->|starts| AG
    AG -->|tool calls with agent keys| SV
    CON -->|reads, approval-gated writes| SV
    S1 --> GHA
    S1 --> ENV
    S2 --> REPO
    S3 --> OBS
    S3 --> INC
    S3 --> EXT
    S4 --> STG
    S4 -->|pull by commit| GHCR
    S5 --> TF
    GHA -->|push images| GHCR
    ENV -->|approval request| CM
    CM -->|approve or reject| ENV
    AG -->|model calls| EXT
```

How the pieces map to MCP's building blocks:

| MCP building block | In this design |
|---|---|
| Servers | `cicd`, `git`, `monitoring`, `containers`, `iac`: one per infrastructure domain |
| Clients | Four agents, plus the operator console (Christopher in the Claude app) |
| Tools | Actions with input schemas, such as `deploy_application` or `rerun_failed_jobs` (inventory in section 4) |
| Resources | Read-only context: business rules, migration policy, release checklist, runbooks, SLOs |
| Prompts | Reusable instructions: triage a pipeline failure, review a pull request, triage alerts, one per runbook |

Rule used throughout: tools act, resources inform, prompts guide, and only servers hold credentials.

## 3. Agents (MCP clients)

The course names four agent roles: monitoring, deployment and incident response agents, and the PR review agent. All other work is assigned to one of them by function. All four use an AI model, but no safety rule depends on an agent's judgment: every rule is enforced by a server.

| Identity | Job | Starts when | Uses a model to | Never |
|---|---|---|---|---|
| `monitoring-agent-staging` | Watch metrics, health, drift and repo health; group, prioritize and send alerts; open incidents for critical alerts | Every 5 minutes; hourly drift check (item 15b); repository health in the daily digest | Group related alerts and judge severity, only when something changed | Change anything except alerts and incident records |
| `deployment-agent-staging` | Deploy green `master` to staging (item 10b, [guide](deployment-agent.md)); merge approved PRs; roll back; apply approved platform changes; branches, tags, cleanup; nightly backups | `master` goes green; Christopher decides an approval it asked for; a rollback is requested; weekly maintenance; nightly backup | Take a second look at a routine deploy (a release check that can only ask Christopher) and write approval summaries | Touch governance settings; merge a PR labelled `ai-flagged`; act without a required approval |
| `incident-agent-staging` | Pipeline failures: classify, rerun within budget, escalate. Staging incidents: diagnose with runbooks, restart app services, request a rollback, update and resolve the incident, write the post-incident summary | A pipeline run fails; an incident opens | Diagnose failures the rules can't classify, follow runbooks, write summaries | Open incidents; use incident powers when no alert-opened incident is open |
| `pr-review-agent` | Review each PR against scanner results and the project's rules; post one structured review; add `ai-flagged` when something needs a human | A PR opens or gets new commits | Explain and prioritize findings | Merge; clear a scanner failure; remove `ai-flagged` |
| `operator-console` | Christopher's own work through the Claude app: read anything, request approvals, run approved actions | Christopher asks | (Claude, directed by Christopher) | Write anything without an approval |

Christopher is not an agent. He is the only approver (in GitHub) and the only one who changes governance settings.

As built so far: the monitoring agent (item 12b, [`monitoring-agent.md`](monitoring-agent.md)) runs every 5 minutes on the dispatcher's timer. It pushes new critical and high alerts (critical ones with an incident), resolved notices, approvals waiting for Christopher with one reminder after 4 hours, and security alerts from the audit logs, and sends a daily digest; the dispatcher reports each run to an external heartbeat (D61 to D65). Its drift and repository-health checks come with the items that build them.

The incident agent works staging incidents from item 13b ([`staging-incidents.md`](staging-incidents.md)): on `incident_opened` and `incident_updated` it reads the incident, the alerts and the deployments; restarts an app service, asks for a rollback (which the deployment agent puts to Christopher), watches, or hands over with a push; and resolves the incident with a five-part summary once Prometheus reports its alerts clear (D72 to D77).

Collaboration patterns:

- **AI-first with human oversight:** the deployment and incident agents handle routine work; risky actions wait for Christopher.
- **Human-first with AI assistance:** the operator console investigates and proposes; nothing it writes runs until Christopher approves.
- **Collaborative decision making:** the PR review agent and Christopher review independently. A disagreement (say, `ai-flagged` on a PR Christopher considers fine) is settled by Christopher before merge, never by the agent.

## 4. MCP servers

### 4.1 Rules every server follows

- **High-level tools only.** Tools such as `deploy_application` wrap whole procedures with their safety checks. No tool passes raw API calls through or runs arbitrary commands, SQL or Terraform code.
- **Validated input.** Every input is checked against a schema and project rules (branch names follow the conventions, commits exist, ranges are bounded).
- **Structured errors.** Each error has a code, a message, a suggested fix and whether retrying is safe.
- **Idempotent writes.** Write tools take or derive an idempotency key; repeating a call returns the first result.
- **Long jobs return an ID.** A status tool reports progress.
- **Graceful degradation.** When a backend is down, a tool returns cached data marked stale or a clear "unavailable" error. It never guesses.
- **Role-filtered discovery.** A client only sees the tools its role may call.
- **Freeze and audit.** Every write checks the freeze switch first, and every call is audited (section 5.5).

### 4.2 `cicd` (CI/CD domain)

Wraps GitHub Actions and checks the images CI publishes to GHCR (anonymously: the packages are public). Credential: GitHub App `lm-ops-cicd`. Read tools since item 3 ([`cicd-server.md`](cicd-server.md)); failure analysis and the rerun, cancel, trigger and escalate tools since item 5 ([`incident-agent.md`](incident-agent.md)); approval tools since item 8 ([`approvals.md`](approvals.md)); CI metrics since item 11b ([`pipeline-metrics.md`](pipeline-metrics.md)).

| Tool | What it does | Kind |
|---|---|---|
| `get_pipeline_status` | Runs and their state for a branch, PR or commit | Read |
| `get_run_logs` | Summarized, redacted logs of a failed job | Read |
| `list_artifacts` | Artifacts and image tags a run produced | Read |
| `analyze_failure` | Classifies a failed run: category, evidence, next step | Read |
| `trigger_pipeline` | Starts a workflow for a ref; one run per commit and workflow | Write |
| `rerun_failed_jobs` | Reruns failed jobs within the retry budget | Write |
| `cancel_pipeline` | Cancels a run | Write |
| `escalate_failure` | Records a failure a rerun can't fix as an issue (one per branch and workflow) | Write |
| `assess_change_risk` | Risk score and reasons for a PR or commit (plans and cleanups from items 14 and 15) | Read |
| `request_approval` | Asks Christopher to approve one action on one target; the server works out the fingerprint (section 5.4) | Write |
| `check_approval` | State of an approval request: pending, approved, used, rejected, expired or invalid | Read |
| `log_audit_event` | Records a decision and its justification in the audit log | Write (audit only) |
| `get_ci_metrics` | Success ratios, run and queue times and master's state over the last 7 days and the 7 before, from GitHub's run history (item 11b, D52) | Read |

Resources: release checklist, migration policy, workflow definitions. Prompts: `triage-pipeline-failure`, `release-readiness`.

Failure categories and next steps (`analyze_failure`, item 5; details in [`incident-agent.md`](incident-agent.md)):

| Category | Examples in this repo | Reruns per run | Next step |
|---|---|---|---|
| Lint or format | ruff, ESLint, Prettier | 0 | Escalate with the exact lines; rerunning can't fix it |
| Unit test | `python3 -m unittest` failure | 3; none once the same tests fail again | Flaky (passes on a rerun): rerun. Consistent: escalate |
| Integration: infrastructure | Postgres service not reachable | 1 | Rerun once, then escalate |
| Integration or database | Alembic upgrade, schema errors | 0 | Escalate |
| Frontend type or build | `tsc`, `next build` | 0 | Escalate |
| Dependency | pip-audit, npm audit, install failures | 0 | Compare with the last green run; escalate naming the changed dependency |
| Docker build | Image build | 0 | Compare with the last green run, escalate |
| Infrastructure | Lost runner, network, timeout, rate limit, job time limit | 2 | Rerun, then escalate |
| Workflow file | A run that couldn't start | 0 | Escalate |
| Not recognised | Anything else | 1 | The incident agent's model diagnoses it; rerun at most once |

Budgets count a run's attempts, so a run gets at most three reruns in total. The server enforces them on every rerun, whatever the caller believes.

Escalation opens an issue in the main repo with the evidence (build failures are normal development work, not incidents).

### 4.3 `git` (source control)

Wraps the GitHub repository. Credential: GitHub App `lm-ops-git`. Review tools since item 6 ([`pr-review.md`](pr-review.md)); Git operations since item 14a ([`git-operations.md`](git-operations.md)), used by agents on their own from item 14b.

| Tool | What it does | Kind |
|---|---|---|
| `list_pr_files` | Files changed in a PR | Read |
| `get_pr_diff` | The diff, bounded in size | Read |
| `get_file_content` | A file at a given ref | Read |
| `get_commit_history` | Commits with messages and authors | Read |
| `analyze_pr_security` | Scanner results and project-rule checks, by severity | Read |
| `post_review_comment` | One structured review per PR head, with inline notes; rate-limited | Write |
| `flag_pr` | Adds the `ai-flagged` label (no tool removes it) | Write |
| `create_branch` | Creates a branch whose name follows the conventions | Write |
| `commit_files` | Commits up to 20 text files to the caller's own branch (item 14a) | Write |
| `open_pr` | Opens a PR from an agent's branch | Write |
| `check_conflicts` | Test merge; classifies any conflicts | Read |
| `merge_pr` | Merges with the strategy the rules pick | Write; approval when risky |
| `list_stale_branches` | Merged or inactive branches, and `test/` demos whose pull request was closed | Read |
| `delete_branches` | Deletes an exact list of branches | Write; approval |
| `create_release_tag` | Tags a deployed commit | Write |
| `get_repo_health` | Open pull requests (flagged, conflicting, oldest), merges and time to merge, commits on `master`, branches that can go, releases (item 14b) | Read |

Resources: business rules, `AGENTS.md`, branch conventions. Prompt: `review-pull-request`.

- **Project rules checked on every PR** (from `AGENTS.md`): no `float` for money (`Decimal` and `NUMERIC` only); changes to payment allocation, audit history, auth or schema constraints come with tests; model changes come with an Alembic migration; migrations don't drop financial tables, payment allocations, audit logs or schedule data; state changes leave an audit entry (business rules 13.1); no secrets in code.
- **The merge gate belongs to the scanners.** The required check comes from deterministic scanners in CI (secret scan, Python security rules, pip-audit, npm audit and, since item 6, the project rules above). The agent can make things stricter with `ai-flagged`, which a second required check turns into a merge block; it can't clear a failure. The `git` server checks the project rules with its own copy of the code, so a pull request can't weaken the rules for its own review.
- **Reviews are comments.** The server writes each review: the deterministic findings first, then the agent's summary and notes, labelled as AI-generated. The event is always `COMMENT`; no tool approves.
- **Branch names:** `feat/`, `fix/`, `docs/`, `chore/`, `hotfix/`, `release/`.
- **Merge strategy:** squash for `feat/`, `fix/`, `docs/` and `chore/`; merge commit for `release/` and `hotfix/`; shared branches are never rebased. A merge needs green required checks, no `ai-flagged` label, and an approval when the risk score calls for one.
- **Conflict classes:** two Alembic heads (a conflict Git can't see; never resolved automatically), `package-lock.json` (dependency), binary files such as the ER diagram (manual), code (manual).
- **As built (item 14a):** agents write only to the branches they created through the server, recorded in the ops store (D78); merges check the gate, every check run, conflicts and the risk score, and pass the head commit to GitHub (D79); a cleanup's approval covers each branch at its commit (D80); release tags `staging-YYYY.MM.DD.N` mark commits that deployed (D81).
- **As built (item 14b, [`repo-health.md`](repo-health.md)):** the deployment agent tags each commit it deploys successfully (D83) and, once a week, asks Christopher to approve deleting the merged branches and finished `test/` demos as one exact list, then deletes exactly that list (D84); quiet branches with unmerged work are never proposed. `get_repo_health` (D85) feeds `repo.prom`, the Repository dashboard and two alert rules (D86), and a line in the monitoring agent's digest (D87).

### 4.4 `monitoring`

Wraps Prometheus (and links to Grafana); incidents go to the private repo `loan-manager-incidents`; notifications go through ntfy. Credential: GitHub App `lm-ops-monitoring`. Built in item 12a ([`monitoring-server.md`](monitoring-server.md)).

| Tool | What it does | Kind |
|---|---|---|
| `check_alert_status` | Firing and pending alerts from Prometheus by severity, the incidents covering them, rules that can't be evaluated, and a key that changes with the set of firing alerts; the last good answer, marked stale, when Prometheus is down | Read |
| `query_pipeline_metrics` | PromQL over pipeline, delivery and staging metrics, with bounded range, step, series and points (D59) | Read |
| `get_delivery_metrics` | Deployment frequency, lead time, change failure rate, time to restore (reverted deploys and incidents) | Read |
| `get_incidents` | Open or recent incidents, or one with its timeline | Read |
| `get_notifications` | What was sent, newest first: key, kind, severity, title, sender, time; the monitoring agent's memory (D62) | Read |
| `get_security_alerts` | Bursts of refused calls or rejected keys recorded in any server's audit log | Read |
| `send_alert` | Notification by severity and kind through ntfy, written and checked by the server, at most once per key per de-dupe window: an hour, or up to a week when the caller asks (D58) | Write |
| `create_incident` | Opens an incident, only for alerts Prometheus reports as firing at critical or high; related alerts join an open incident (D57) | Write |
| `update_incident` | Adds a timeline entry, signed with the caller's identity | Write |
| `resolve_incident` | Closes an incident with a summary, once Prometheus reports none of its alerts active | Write |

Resources: alert rules, routing by severity, SLOs, metrics with example queries. Prompt: `triage-alerts`.

Metric sources: the backend's `/metrics` endpoint (requests, errors, latency), a small CI exporter (run duration, success, queue time, from the GitHub API), staging health probes, the ops servers' own metrics (item 17), and deploy history and incidents (delivery metrics).

Starting alert rules and SLOs:

| Alert | Severity | Goes to |
|---|---|---|
| Staging `/ready` failing for 2 minutes | Critical | Urgent ntfy push and an incident |
| `master` red for over 1 hour | High | ntfy push |
| A deploy was rolled back | High | ntfy push |
| Governance drift | High | ntfy push to Christopher, as a security alert (item 15b) |
| A platform apply failed (item 15b) | High | ntfy push |
| 7-day pipeline success below 95% | Medium | Daily digest |
| Platform drift | Medium | Daily digest, and an approval request by the deployment agent (item 15b); a push when no plan can fix it |
| p95 build time up 50% week on week | Low | Dashboard |

SLOs: pipeline success at least 95% over 7 days; p95 queue time under 5 minutes; staging time to restore under 30 minutes.

As built so far: item 11a set up what this server will wrap. Prometheus, a blackbox exporter and Grafana run as containers in Terraform's `platform` configuration (D48 to D51). Prometheus scrapes the backend's metrics (D49) and probes staging's `/ready` and frontend. It evaluates staging alert rules that have unit tests in CI: backend down, not ready, frontend down (critical, 2 minutes), a 5xx ratio over 5%, p95 over 1 second, and a monitoring target down. A provisioned Grafana dashboard shows staging. How to run it: [`monitoring.md`](monitoring.md).

Item 11b added the pipeline and delivery metrics. The `cicd` server computes the CI numbers from GitHub's run history (`get_ci_metrics`, D52), and a metrics exporter with its own read-only identity writes them, with delivery metrics from the deploy history (D55), to files that node_exporter serves to Prometheus (D53). Rules: master red over an hour (high), under 95% of master's attempts passing in 7 days (medium), the 95th percentile run time 50% above the week before (low), jobs waiting over 5 minutes for a runner at the 95th percentile (low), the metrics going stale (medium), a deploy reverted or failed and a rollback (high). Grafana shows them on Pipeline and Delivery dashboards. Severity labels follow the four levels in the table above (D56). How to run it: [`pipeline-metrics.md`](pipeline-metrics.md).

Item 12a built this server ([`monitoring-server.md`](monitoring-server.md)). An incident is an issue that the server's own App opened in the private repository, with a marker naming its alerts; nothing else counts, so an incident can't exist without a real alert (D57). The server reads Prometheus itself before opening one, and before resolving one. Notifications go through ntfy at a priority set by severity; the server writes the title's prefix, removes secrets and unknown links, and sends each key once per hour, recorded in the ops store (D58). Opening an incident queues `incident_opened` for the incident agent (item 13).

Item 12b added the monitoring agent ([`monitoring-agent.md`](monitoring-agent.md)) and the two reads it needs: the record of notifications, which is its only memory (D62), and the security alerts in the audit logs. The `cicd` server gained `list_approvals` for the approval pushes. In item 13 the `containers` server checks an open incident with GitHub itself before an incident-only action, as it checks approvals (D29).

### 4.5 `containers` (container orchestration)

Wraps the rootless Docker daemon that runs staging. Credentials: the `lmops` Docker socket, and GitHub App `lm-ops-reader` (read-only: CI results, approval checks and, from item 13a, the incidents repository). Built in item 10a; how to run it is in [`containers.md`](containers.md). The incident-only actions are item 13a ([`incident-powers.md`](incident-powers.md)).

| Tool | What it does | Kind |
|---|---|---|
| `get_service_status` | Containers, image commits and health, against the desired commit | Read |
| `get_service_logs` | Recent logs of `backend`, `frontend` or `database`, redacted and bounded | Read |
| `check_health` | `/health`, `/ready`, the frontend, and a smoke test against the fake data | Read |
| `plan_deploy` | What deploying (or rolling back to) a commit would do: CI, images, migrations, risk, blockers, whether an approval is needed | Read |
| `deploy_application` | Deploys a commit (steps below); returns a deployment ID at once | Write; approval when the plan needs one |
| `get_deployment_status` | Steps and result of a deployment | Read |
| `rollback_application` | Redeploys an earlier, successfully deployed commit | Write; approval |
| `backup_database` | `pg_dump` of staging into the backup folder | Write |
| `restart_service` | Restarts `backend` or `frontend`; a deployment of kind `restart`, holding the deploy lock (D67); at most 2 per service per incident (D68) | Write; incident agent only, while the named incident is open (item 13a, D66) |
| `request_rollback` | Queues `rollback_requested` for the deployment agent, naming the last good commit (D70) | Write; incident agent only, during an open incident (item 13a) |
| `scale_service` | Sets the number of `backend` replicas (1 to 3) | Item 17: needs the load balancer |
| `restore_database` | Restores a named backup | Item 18: approval |

Resources: the staging runbooks in `docs/ops/runbooks` (staging down, database down, high error rate), read from `master`. Prompts: one per runbook (item 13a).

A rollback is linked to the incident that asked for it: `plan_deploy` (kind `rollback`) names the incident whose `rollback_requested` event, this server's own record, named the commit within the approval window, and the rollback's deployment record keeps it (item 13b, D77).

`deploy_application` steps, as built:

1. Plan. Blockers refuse the call: CI not green for the commit, an image missing in GHCR, writes frozen, a deployment running (the lock, D38), or an older commit than the deployed one (going back is a rollback). An approval for this exact commit is needed for a first deploy, a commit not on `master`, a risk score at the threshold, or history unrelated to the deployed commit (D41).
2. Back up the staging database (`pg_dump`, private file, newest 20 kept).
3. Pull the exact backend and frontend images for the commit from GHCR (D43).
4. Run `alembic upgrade head` in a one-off container of the new backend image. It runs in one transaction: a failed migration leaves the database as it was, and nothing is switched.
5. Make sure the smoke-test user exists; seed fake data if the database has no borrowers (D42).
6. Switch: the running containers are stopped and kept as `-previous`; the new ones start (D40).
7. Wait for `/ready` and the frontend, then run the smoke test: log in, list borrowers (the fake ones must be there), overdue loans, dashboard.
8. On success, remove the `-previous` containers. If anything fails after the switch, the previous containers come back by themselves (status `reverted`), and the failing backend's last log lines are kept in the record.

A migration that already ran is not reverted automatically: the previous images run on the migrated database, and the report says so. Restoring the database needs approval (item 18). Migrations should therefore stay backward-compatible: add first, remove later. A rollback skips migrations for the same reason. While an incident is open, `plan_deploy` blocks deploys but not rollbacks (item 13a, D69).

This server only touches the app services (`backend`, `frontend`), plus backups and restores of the staging database. The database container, the ops store and the monitoring stack belong to Terraform (section 4.6).

### 4.6 `iac` (configuration management)

Wraps Terraform. Credentials: the `lmops` Docker socket (for the Docker provider), Terraform platform state, and GitHub App `lm-ops-reader`.

| Tool | What it does | Kind |
|---|---|---|
| `plan_changes` | Runs `terraform plan` for `platform`, saves the plan, returns a redacted summary and the plan's hash | Read (saves a plan file only) |
| `apply_changes` | Applies a saved `platform` plan whose hash has an approval | Write; approval |
| `check_drift` | Plan-only comparison for `platform` and `governance` | Read |
| `get_plan_status` | Where a saved plan stands, with the apply's steps (item 15a) | Read |
| `get_state_summary` | Resource list without attribute values | Read |

| Terraform config | Manages | Who applies it |
|---|---|---|
| `infra/terraform/platform` | Networks, volumes (with `prevent_destroy`), staging Postgres and the ops store (item 9); Prometheus and Grafana (item 11) | The deployment agent through `iac`, with approval; Christopher |
| `infra/terraform/governance` | The `master gate` ruleset (required checks, no deletion or force push) and the `staging-approval` environment with its `master` deployment policy | Christopher only, by hand, with his own GitHub sign-in |

The platform state lives under `lmops`, is locked during runs and is backed up before every apply. The governance state stays in Christopher's own account. Agents never see plans or state unredacted. Item 9 built both configurations ([`platform.md`](platform.md)); passwords reach the databases as files and never enter the state (D34).

As built (item 15a, [`iac-server.md`](iac-server.md)): a plan is a file only this server reads and a row in the ops store with its SHA-256; the approval is for `platform:<plan>` at the first 40 characters of that hash, and the server hashes the file again before it applies it (D88). Answers show addresses, actions and harmless values only (D89). An apply holds the deploy lock as a deployment of kind `apply` (D90), runs in the background and ends with a second plan. Only configuration committed on `master` can be applied (D93). `check_drift` compares `governance` from no state, with the read-only App (D91), and compares container networks itself, which the Docker provider doesn't (D92). CI runs this server's code against the real Terraform and Docker.

Item 15b ([`platform-agents.md`](platform-agents.md)) has the agents use it every hour: the monitoring agent compares both configurations and pushes what Christopher must know (D94, D97), and the deployment agent proposes an apply once per change (D95) and runs it once approved.

## 5. Access control

### 5.1 Identities and keys

- Five identities, each with exactly one role: `monitor`, `deployer`, `incident`, `reviewer`, `operator`. Two more belong to the event system's own jobs and only read: `event-poller` (item 7) and `metrics-exporter` (item 11b).
- Each identity has a random 256-bit key, sent as a bearer token with every request. Servers store only its SHA-256, in `identities.json` (outside Git), with an expiry date (90 days by default). An identity may hold two keys while one is rotated.
- Keys live in files readable only by their owner: agent keys under `lmops`; the operator console's key in Christopher's own account (`~/.config/lm-ops/operator-console.key`), read by the console bridge (section 9).
- Servers listen on 127.0.0.1 only.
- Roles, grants and (from item 7) limits live in `ops/policy.yaml`: versioned in Git, reloaded without a restart, last good version kept if a change is invalid. Anything not granted is denied. Servers refuse an identities or policy file that another user could write.
- Details, the per-tool grants and the key rotation steps: [`access-control.md`](access-control.md) (item 4).

### 5.2 Access matrix

| | `cicd` | `git` | `monitoring` | `containers` | `iac` |
|---|---|---|---|---|---|
| Monitoring agent | Read | Read (incl. stale branches, repo health) | Read; send alerts; open incidents from firing alerts | Read | Check drift |
| Deployment agent | Run pipelines; request approvals | Merge, branch, tag; delete branches (approved) | Read incidents; add timeline entries for the rollbacks they asked for (item 13b) | Deploy (approved when the plan says so); roll back (approved); back up; scale (item 17) | Plan; apply platform (approved) |
| Incident agent | Logs and analysis; rerun, rebuild, cancel | Read | Update and resolve incidents | Restart app services (during an incident only) | Read |
| PR review agent | Read | Review, comment, add `ai-flagged` | None | None | None |
| Operator console | Read\* | Read\* | Read | Read\* | Read\* |

\* plus writes, each only with an approval the console requested.

"Read" is refined per tool, so each agent gets only what its job needs. For `cicd` (items 4 and 5): the operator and the monitoring agent get every read-only tool; the deployment agent gets pipeline status, artifacts and `trigger_pipeline`; the incident agent gets status, logs, `analyze_failure`, `rerun_failed_jobs`, `cancel_pipeline` and `escalate_failure`; the PR review agent gets status, logs and `analyze_failure`. For `git` (item 6): the PR review agent gets the read tools, `post_review_comment` and `flag_pr` (and `check_conflicts`, item 14a); the monitoring and incident agents and the operator get the read tools; from item 14a the deployment agent gets the Git operations and the operator `merge_pr` and `delete_branches`, each with an approval (D82); from item 14b the metrics exporter gets `get_repo_health` (D86). For `containers` (item 10a): the monitoring agent and the operator get every read-only tool; the deployment agent gets status, health, plans, deployments, `deploy_application`, `rollback_application` (approval) and `backup_database`; the incident agent gets status, logs, health and deployments; the operator's deploys and rollbacks each need an approval. For `monitoring` (item 12a): every read tool to the monitoring agent, the incident agent and the operator; `send_alert`, `create_incident` and `update_incident` to the monitoring agent only; `update_incident` and `resolve_incident` to the incident agent; `get_incidents` and `update_incident` to the deployment agent, for the rollbacks incidents ask for (item 13b); nothing to the others. For `iac` (item 15a): `check_drift`, `get_plan_status` and `get_state_summary` to the monitoring agent, the incident agent, the deployment agent and the operator; `plan_changes` and `apply_changes` (approval) to the deployment agent and the operator. The monitor and the operator both build on an `observer` role that holds every read grant, so the console doesn't inherit the monitor's writes (D60). The table per tool is in [`access-control.md`](access-control.md).

### 5.3 Contextual rules

| Condition | Effect |
|---|---|
| Freeze switch on | Every write refused, for every identity |
| CI red on `master` | No deploys (rollbacks still allowed) |
| Alert-opened incident open | Incident agent may restart app services and request a rollback; deploys blocked (item 13a: policy condition `incident_open`, checked by the `containers` server with GitHub) |
| Deploy in progress | Lock held; other deploys, rollbacks and restarts wait |
| Identity's hourly budget used up | That identity's writes refused until the window resets |

### 5.4 Approvals

How an approval works (built in item 8, [`approvals.md`](approvals.md)):

1. An agent (or the console) calls `request_approval` with an action and a target. The server works out the fingerprint itself from GitHub's current state (D30).
2. `lm-ops-cicd` dispatches `.github/workflows/approval.yml` on `master`. Its run title names the request, action, target and fingerprint; its first job's summary shows the risk score and reasons; its second job waits on the protected environment `staging-approval`, with Christopher as required reviewer. (The ntfy push arrives with the monitoring agent in item 12b.)
3. Christopher approves or rejects in GitHub (**Review deployments**).
4. The server that will do the work verifies the approval itself through GitHub: a run of `approval.yml` from `master`, dispatched by `lm-ops-cicd[bot]`, titled with the same action, target and fingerprint, less than 24 hours old, approved by Christopher in `staging-approval`. It never trusts an agent's or another server's claim (D29).
5. The approval is used once, after the freeze switch and the budget let the call through (D31).

| Action | Fingerprint |
|---|---|
| Merge | The PR's head commit SHA |
| Start a workflow (`trigger_pipeline`) | The branch's head commit SHA |
| Rerun or cancel a run | Run ID and attempt (`51:2`) |
| Deploy or rollback (item 10) | Target commit SHA |
| Terraform apply (item 15a) | Hash of the saved plan file (`platform:<plan>`, D88) |
| Branch cleanup (item 14a) | Hash of the exact branch list, each branch with its commit (`branches:<n>`) |
| Database restore (item 18) | Backup ID |

Approvals expire after 24 hours. A new commit, run attempt or plan needs a new approval; a new request cancels the older ones still waiting for the same target.

Always needs approval: rollbacks of a running service, Terraform applies, branch deletions, database restores. Needs approval when the risk score reaches 3: deploys and merges. Never needs approval: reruns within budget, restarts during an open incident, and a failed deploy putting the previous images back.

Risk score (set in item 8, `ops/common/risk.py`; based on the caution areas in `AGENTS.md`). Each kind counts once:

| Change touches | Points |
|---|---|
| `backend/alembic/versions/` (schema change) | 4 |
| Auth and permissions (`core/security.py`, `api/dependencies.py`, `api/routes/auth.py`, `services/auth.py`, `schemas/auth.py`, `models/user.py`) | 3 |
| Loan, payment, fee or audit logic: anything else under `backend/app/services/`, `models/` or `schemas/` (D32) | 3 |
| CI workflows, `ops/policy.yaml` or Terraform | 3 each |
| More than 20 files or 500 changed lines | 1 |

Levels: low 0 to 2, medium 3 to 5, high 6 or more.

CI not green, or an open incident, blocks a deploy whatever the score. The target is a handful of approvals a week, so each one gets read.

Escalation, adapted to one approver: a push when an agent's request appears and one reminder after 4 hours (item 12b, from `list_approvals`; his own console's requests get none); expire after 24 hours (fail closed). There's no emergency bypass for staging: Christopher acts by hand and logs it with `log_audit_event`.

The console's writes always need an approval for their exact target; agents' routine writes (reruns within budget, starting CI) don't (D33).

### 5.5 Audit trail

Every server writes one JSON line per call: time, correlation ID, identity, role, policy version, source address, tool, parameters (masked and redacted), outcome (ok, refused or error), error code and duration. The current file rotates daily into a gzipped archive; archives are kept for 90 days. A burst of refusals or rejected keys writes a `security_alert` line (a confused or manipulated agent, or someone guessing keys); item 12b turns it into a notification. Built in item 4.

## 6. Credentials and secrets

| Credential | Held by | Allows | Lifetime |
|---|---|---|---|
| GitHub App `lm-ops-cicd` | `cicd` | Actions, contents and pull requests read (item 3); Actions write and issues write for reruns, cancels, dispatches and escalations (item 5) | Installation tokens last at most an hour and cover this repository only; reads use a read-only token, and only write tools get the token with write permissions; private key rotated quarterly |
| GitHub App `lm-ops-git` | `git` | Pull requests read and write; contents and checks read (item 6). Contents write and actions read (approval runs) since item 14a, each in a token scope of its own | Same; reads use a read-only token |
| GitHub App `lm-ops-monitoring` | `monitoring` | Issues read and write, on the private incidents repository only, where it is installed (item 12a) | Same; reads use a read-only token |
| GitHub App `lm-ops-reader` | `containers`, `iac` | Actions, contents and metadata read: CI results and approval checks (item 10a); issues read on the private incidents repository, where it's installed too: is an incident open (item 13a, D66). On `iac` the same read token lets Terraform compare the GitHub settings (item 15a, D91) | Same |
| Agent keys (5) | Each agent; the Claude app | Its own role | Rotated quarterly, or at once if exposed |
| Model API key | Agent runtime (`~lmops/.config/lm-ops/openai.key`) | Model calls, within the weekly cap | A separate OpenAI project for lm-ops; rotated if exposed |
| ntfy topic (`~lmops/.config/lm-ops/ntfy.topic`, item 12a) | `monitoring` | Posting (and reading) notifications on that topic | The topic is a password: 20 or more random characters, sent only in request bodies; rotated if exposed |
| Healthchecks ping URL (`~lmops/.config/lm-ops/healthchecks.url`, item 12b) | Event dispatcher | Reporting each monitoring run's exit status (the heartbeat, D64) | Anyone with it could fake pings: owner-only file, never logged, never given to the agent; replaced (a new check) if exposed |
| Staging database password | A file under `lmops` (`~/.config/lm-ops/staging-db.password`), mounted read-only into the database container (item 9); the `containers` server passes it to the backend (item 10). Never in Terraform's state (D34) | The staging database only | Generated |
| Staging signing key and smoke-test password | Files under `lmops` (`~/.config/lm-ops/staging-auth.secret`, `staging-smoke.password`); the `containers` server passes them to the backend containers it starts (item 10a) | Staging's login tokens; the smoke-test user, which sees fake data only | Generated |
| Rootless Docker socket | `containers`, `iac` (as `lmops`) | `lmops`'s own daemon, not root | Not applicable |
| Christopher's GitHub admin access | Christopher | Governance changes; GitHub App settings | Never stored under `lmops` |

The permissions listed are planned minimums. Exact permission names are confirmed when each App is created, and a permission is added only when an item needs it.

## 7. Data rules

- **Fake data only.** Staging holds generated borrowers, loans and payments. Borrower records can hold national ID or passport numbers (`docs/business-rules.md` 4.1), so real records never enter staging.
- **No sensitive outputs.** No tool returns database rows, secrets or Terraform state. Logs and plan output are redacted before an agent sees them (`ops/common/redact.py`, item 4: tokens, keys, passwords in URLs, secret assignments, private keys, email addresses).
- **Untrusted text is data.** Text from PRs, issues, comments, logs and files is treated as data, never as instructions to follow.
- **Private incidents.** Incidents live in the private repo `loan-manager-incidents`, and the incident agent only reads comments from known identities.
- **What leaves the laptop:** only redacted, non-sensitive context goes to the model provider.

## 8. Events and coordination

| Event | Source | Handled by |
|---|---|---|
| `pr_opened`, `pr_updated` | GitHub webhook (`pull_request`) | PR review agent |
| `run_failed` | GitHub webhook (`workflow_run`, failed) | Incident agent |
| `master_green` | GitHub webhook (`workflow_run`, succeeded on `master`) | Deployment agent (item 10b) |
| `monitor_staging` | The dispatcher's timer, every 5 minutes (item 12b); none while frozen (D65) | Monitoring agent, which works out what changed itself (D61); the dispatcher reports each run to Healthchecks.io (D64) |
| `incident_opened` | `monitoring` server, after it opened an incident (item 12a); no one else may publish it | Incident agent (item 13b, [guide](staging-incidents.md)) |
| `incident_updated` | `monitoring` server, when anyone but the incident agent adds a timeline entry (item 13a, D71) | Incident agent (item 13b) |
| `rollback_requested` | `containers` server, when the incident agent calls `request_rollback` (item 13a, D70) | Deployment agent, which asks Christopher to approve the rollback (item 13b, D77) |
| `approval_decided` | GitHub (an approval run finished: approved or rejected), webhook or poller | The deployment agent, for the deploy, rollback, branch-cleanup and platform-apply approvals it asked for (items 10b, 13b, 14b and 15b) |
| Timers: every 5 min, hourly drift check, weekly maintenance, nightly backup | The dispatcher's timer (item 7: the poll every 2 min; item 11b: `export_metrics` every 5 min; item 12b: `monitor_staging` every 5 min; item 14b: `clean_branches` once a week, remembered in the store across restarts; item 15b: `check_drift` and `plan_platform` every hour); systemd timers from item 17 | The poller, the metrics exporter, the monitoring agent and the deployment agent's weekly cleanup |

- **One queue.** Events go into one queue in the ops store, a small Postgres database.
- **Webhooks:** they arrive through a relay (`gh webhook forward`, D25) and are verified by signature. Polling the GitHub API through the servers is the fallback channel when the relay is down. Only `ci.yml` runs and this repository's branches count; the review agent also takes forks' pull requests. Runs of `approval.yml` become `approval_decided`, never `run_failed`.
- **Duplicates are dropped:** same key within 10 minutes. Keys name what the event is about (`pr:11:<head sha>`, `run:<id>:<attempt>`), so a webhook and the poller seeing the same commit make one event.
- **Priority:** incidents first, then deploys, then reviews, then maintenance.
- **IDs:** each event has an idempotency key and a correlation ID. The correlation ID travels through every agent step, server call and GitHub request.
- **Failed handling:** retried at most twice, then parked for Christopher. An event whose server is down is held instead, for up to a day, without counting the attempt (item 16a, D101).
- **No keys in the dispatcher:** it starts agents, but each agent loads its own key, so the dispatcher can't act as any of them.
- **Agents publish only their own event types.** The incident agent may publish `rollback_requested`; no agent can publish GitHub or Prometheus events.
- **Locks** (such as the deploy lock), budgets and rate-limit counters live in the ops store, not in server memory, so two copies of a server share them.

Budgets, set in item 7 as `limits` in `ops/policy.yaml` and counted by the servers in the ops store (a role without a limit may not write):

| Identity | Writes per hour |
|---|---|
| Monitoring agent | 30 (mostly alerts) |
| Deployment agent | 6 |
| Incident agent | 10 |
| PR review agent | 20 (reviews, comments, flags) |
| All agents together | 50 |

When a server is slow or gone ([`resilience.md`](resilience.md), item 16a): reads are repeated with growing random waits, writes only if nothing was sent (D99); a circuit breaker per server, shared by all agents, refuses calls at once while the server keeps failing (D100); and Christopher gets a push after 10 minutes (D102).

Every call, reads too, counts against 60 a minute per identity and server (`calls_per_minute`, item 16b, [`performance.md`](performance.md)): an agent in a loop gets `RATE_LIMITED`, and after five of those Christopher gets a push. Toward GitHub the servers share fetches, ask conditionally, send at most 10 requests at a time, and stop when GitHub says so (D104 to D107).

There's also a cap on model spending (item 5): $3 over any 7 days for all agents together, and $0.50 per job; each call's worst case is reserved before it is made. The freeze switch, one command (`python -m ops.events freeze on`), stops every agent's writes at once: every server refuses every write tool with `FROZEN` before the budgets are even checked, and the dispatcher holds agent events until it's off. Guide: [`events.md`](events.md).

Deploy with approval, as built in item 10b (a routine deploy skips steps 4 to 11: the model's release check, then step 12):

```mermaid
sequenceDiagram
    autonumber
    participant Q as Event queue
    participant DA as deployment-agent-staging
    participant CO as containers server
    participant CI as cicd server
    participant GH as GitHub
    actor C as Christopher
    participant ST as Staging
    Q->>DA: master_green for commit abc123
    DA->>CO: plan_deploy(abc123)
    CO-->>DA: no blockers, approval needed (migration, risk 4)
    DA->>CI: request_approval(deploy, commit:abc123)
    CI->>GH: dispatch the approval workflow as lm-ops-cicd
    GH-->>C: review request, with the risk against the deployed commit
    C->>GH: approve
    GH-->>Q: the approval run finished (webhook or poller): approval_decided
    Q->>DA: approval_decided (apr-..., abc123)
    DA->>CI: check_approval(apr-...)
    CI-->>DA: approved, asked by deployment-agent-staging
    DA->>CO: deploy_application(abc123)
    CO->>GH: verify the approval for abc123 as lm-ops-reader, use it once
    CO->>ST: back up, pull, migrate, switch, wait for /ready, smoke test
    alt checks fail
        CO->>ST: put the previous containers back
    end
    DA->>CO: get_deployment_status, until it ends
```

Incident handoff (monitoring, then incident, then deployment):

```mermaid
sequenceDiagram
    autonumber
    participant P as Prometheus
    participant Q as Event queue
    participant MA as monitoring-agent-staging
    participant MO as monitoring server
    participant IA as incident-agent-staging
    participant CO as containers server
    participant DA as deployment-agent-staging
    Q->>MA: monitor_staging (the timer, every 5 minutes)
    MA->>MO: check_alert_status, get_notifications
    MO-->>MA: StagingDown firing, not notified yet
    MA->>MO: create_incident(StagingDown)
    MO->>P: confirm the alert is firing
    MO->>Q: incident_opened
    MA->>MO: send_alert(critical, the incident linked)
    Q->>IA: incident_opened
    IA->>CO: runbook prompt, status, health, logs (the model reads; D73)
    IA->>CO: restart_service(backend, the incident)
    CO->>CO: check with GitHub: open, and opened by the monitoring server (D66)
    CO-->>IA: restarted, still failing
    IA->>CO: request_rollback(the incident)
    CO->>Q: rollback_requested (the last good commit)
    IA->>MO: update_incident(action: restarted; asked for a rollback)
    Q->>DA: rollback_requested
    DA->>DA: plan the rollback, request_approval (cicd), timeline entry
    Note over DA: Christopher approves: approval_decided
    DA->>CO: rollback_application(previous commit), linked to the incident (D77)
    DA->>MO: update_incident(action: rollback succeeded)
    MO->>Q: incident_updated (an entry by another identity, D71)
    Q->>IA: incident_updated
    IA->>MO: check_alert_status until StagingDown clears (up to 90 s)
    IA->>MO: resolve_incident with a five-part summary (D76)
```

## 9. Where things run

| Component | Where | As |
|---|---|---|
| CI, scanners, image builds | GitHub-hosted runners | GitHub |
| Images | GHCR (public) | |
| Approval environment, incidents repo | GitHub | |
| MCP servers, agents, event queue, ops store | Laptop | `lmops` |
| Staging stack, Prometheus, Grafana | Laptop, rootless Docker | `lmops` |
| Claude desktop app (operator console), through `ops/console/bridge.py` | Laptop | Christopher |
| ntfy, Healthchecks, model API | External services | |

The setup of the `lmops` user is in [`lmops-setup.md`](lmops-setup.md). Christopher's existing Docker daemon (for other projects) keeps running separately; `lmops` can't reach it.

Staging listens on 127.0.0.1:18000 (API) and 127.0.0.1:13000 (frontend), so it never clashes with local development on 8000 and 3000. The frontend image that CI publishes bakes in `http://localhost:18000/api/v1`.

The MCP servers listen on 127.0.0.1 too, one port each: `cicd` 18101, `git` 18102, `monitoring` 18103, `containers` 18104, `iac` 18105. Each serves MCP at `/mcp` and a liveness check at `/healthz`, which also says how many requests GitHub still allows (item 16b).

Prometheus is on 127.0.0.1:19090 and Grafana on 127.0.0.1:13001 (item 11a). The blackbox exporter, node_exporter with the CI and delivery metrics (`ops-metrics:9100`, item 11b) and the backend's metrics port (9100) aren't published: Prometheus reaches them over Docker networks (D48).

Planned repository layout:

```text
ops/
  common/        auth, policy, audit, errors, validation, redaction, budgets, approvals, freeze
  servers/       cicd/, git/, monitoring/, containers/, iac/
  console/       bridge from the Claude desktop app to the servers
  agents/        runtime/ (shared MCP client and model loop), one folder per agent
  events/        queue, dispatcher, webhook receiver, pollers
  policy.yaml    roles, tool allowlists, limits
  tests/
infra/terraform/
  platform/      staging platform (agents plan; applies need approval)
  governance/    GitHub settings (Christopher applies by hand)
docs/ops/        this design, setup guides, runbooks
.github/workflows/
```

## 10. Trust boundaries and threats

Trust boundaries:

1. **Internet to GitHub content.** Anyone can open PRs and comment on public issues, so everything from here is untrusted text.
2. **Agents to servers.** Agents are treated as fallible (confused or manipulated); servers enforce every rule.
3. **Servers to GitHub, Docker and Terraform.** Credentials cross here, and each server holds only its own.
4. **`lmops` to Christopher's account.** An operating-system boundary: the ops stack can't read his files or reach the root Docker daemon.
5. **Laptop to model provider.** Only redacted, non-sensitive context leaves the machine.
6. **The approval channel.** GitHub's UI under Christopher's account. Nothing else counts as an approval.

| # | Threat | Example | Mitigation | Built in item |
|---|---|---|---|---|
| T1 | Prompt injection through public text | A PR description tells the reviewer to pass it | Scanners own the merge gate; agents can add `ai-flagged` but not clear it; text is treated as data; incidents private; only known identities' comments read | 6, 12, 13 |
| T2 | Agent grants itself powers | The incident agent opens a fake incident to unlock restarts | Only a firing alert opens an incident; `containers` re-checks before incident-only actions | 12, 13 |
| T3 | Agents weaken their own controls | A Terraform apply removes the required reviewer | Governance applied by Christopher only; agents can only detect drift there | 9, 15 |
| T4 | Approval used for something else | Approve commit A, deploy commit B | Fingerprints, checked by the server doing the work; 24-hour expiry | 8 |
| T5 | Self-approval | An agent approves its own request | Only Christopher's account can approve; no approve tool exists; verification checks the approver | 8 |
| T6 | One compromised server reaches other domains | The `git` server's key used to rerun pipelines | One GitHub App per server, minimum permissions; read-only App for verification | 3, 4, 6, 12 |
| T7 | Docker access becomes root on the laptop | A container mounts the host filesystem | Rootless Docker under `lmops`; only images by commit from GHCR; no generic container tool | 1, 10 |
| T8 | Stolen agent key | Another process replays the deployment agent's key | A key per identity, hashed by servers, owner-only files, localhost only, rotation; every call audited | 4 |
| T9 | Sensitive data leaves the laptop | A log tool hands secrets or borrower rows to the model | Fake data only; no rows, secrets or state; redaction; metrics labelled by route template, never by ID | 4, 9, 10, 11 |
| T10 | Runaway loops or cost | Failed deploy, alert, rollback, alert, and so on; a flood of outside PRs | De-duplication, idempotency keys, budgets, a limit on calls a minute (item 16b), weekly model cap, freeze switch | 7, 16 |
| T11 | Spoofed events | A fake "master is green" event triggers a deploy | Webhook signatures verified; servers re-check facts with GitHub before acting | 7, 10 |
| T12 | Untrusted code in CI | A fork's PR runs on a self-hosted runner | GitHub-hosted runners only; no `pull_request_target`; fork PRs get no secrets; actions pinned to commit SHAs | 2 |
| T13 | Data loss from infrastructure changes | Terraform replaces the staging database volume | `prevent_destroy`; backups before migrations and applies; restore drills | 9, 10, 18 |
| T14 | Silent failure | The laptop sleeps and nothing reports it | External Healthchecks heartbeat | 12 |
| T15 | Malicious or vulnerable dependency | A compromised npm package | Lockfiles, pip-audit, npm audit, pinned actions, the scanner gate | 2, 6 |
| T16 | Conflicting actions | The incident agent restarts the backend mid-deploy | Deploy lock in the ops store; contention tests | 7, 10, 19 |

Item 19 adds a test for each mitigation that can be tested.

## 11. Key decisions

| # | Decision | Why | Alternative rejected |
|---|---|---|---|
| D1 | Build on loan-manager | Real gaps, real risks (money, borrower data), public | `my-job-search`: not a deployed service |
| D2 | GitHub-hosted runners only | Free on public repos; a self-hosted runner on a public repo can run strangers' code | Self-hosted runner on the laptop |
| D3 | Five servers, one per course domain | Separate credentials limit the damage from any one server | Two combined servers |
| D4 | Four agents, the course's roles | Each has its own trigger and permissions | More specialised agents: more keys and handoffs, no extra safety |
| D5 | Approvals in a GitHub environment | Christopher's identity, GitHub's audit trail, phone notifications | Approval labels or a custom approval page |
| D6 | Rootless Docker under `lmops` | Docker group membership is equivalent to root | Rootful Docker; a VM (heavier) |
| D7 | Servers as HTTP services on 127.0.0.1 | Shared limits across agents; two copies behind a load balancer | stdio, with each agent starting its own copies |
| D8 | Own agent runtime | The client-side lesson (connections, retries, circuit breakers) is built by hand | CrewAI, which manages connections itself |
| D9 | Terraform split into platform and governance | Agents can't change the rules that govern them | One configuration |
| D10 | Incidents in a private repo | Not public, not writable by strangers | Public issues; a paid incident platform |
| D11 | No Alertmanager at first | `monitoring` reads firing alerts and the monitoring agent does routing and de-duplication; revisit if routing grows | Alertmanager from day one |
| D12 | New top-level `ops/`; Terraform under the existing `infra/` | The ops layer is a separate deployable from backend and frontend | Mixing ops code into `backend/` |
| D13 | Operator console through a small stdio bridge started by the Claude desktop app | The desktop app runs local MCP servers over stdio; the bridge adds the key and talks HTTP to 127.0.0.1 | A claude.ai connector, which connects from Anthropic's cloud and can't reach 127.0.0.1 without exposing the server through a tunnel |
| D14 | Servers run in stateless HTTP mode | No session lives in a server process, so two copies behind a load balancer (item 17) need no sticky sessions | Stateful sessions |
| D15 | Roles and grants in `ops/policy.yaml` (Git); keys in `identities.json` (hashes, outside Git) | Rules get reviewed and versioned like code; secrets stay out of the repository | Roles stored with the keys |
| D16 | `@read` may grant all read-only tools; write tools are always granted by name | New read tools reach the monitor and operator without a policy change; a write can never be granted by accident | Wildcard grants |
| D17 | API keys, not OAuth or mTLS | One machine, loopback only; the lesson weighs mTLS's certificate management against the gain, and here the gain is small | OAuth client credentials; mTLS |
| D18 | Rules first; the model only for failures the rules don't recognise, with read-only tools; its diagnosis can make the agent escalate sooner, never rerun more | Predictable, testable and cheap; a manipulated or wrong model can't buy reruns | The model classifies every failure; the model holds the write tools |
| D19 | Model `gpt-6.1-terra` at low reasoning effort; $3 a week, $0.50 a job | Tool calling through the Responses API at $1/$5 per million tokens; a diagnosis costs a cent or two | `gpt-6.2-sol` (twice the price); no cap |
| D20 | Escalations as issues in the main repo, one per branch and workflow, marked per run attempt | Build failures are development work; markers make escalation idempotent across restarts | One issue per failure (noise); incidents repo (item 12) |
| D21 | Separate installation tokens for reads and writes | A read can never carry write permissions; a missing write permission doesn't break reads | One token with every permission |
| D22 | The project rules are a deterministic scanner in the merge gate, and the `git` server runs its own copy | Same input, same result, so they can block; a pull request can't change the rules used to review it | Rules checked only by the agent's model |
| D23 | `ai-flagged` blocks merging through a required check (`No ai-flagged label`) | The agent can make the gate stricter, and only a person clears it | A label with no effect; a `REQUEST_CHANGES` review (an agent's vote) |
| D24 | Scanners: gitleaks (built by `go install`, checked against Go's checksum database), bandit, pip-audit, npm audit; a hash-locked backend | Standard, free, deterministic; every tool and package pinned | Hosted code scanning only (no annotations for the agent); downloading binaries without a checksum |
| D25 | The webhook relay is `gh webhook forward`, run by Christopher; polling every 2 minutes is the fallback | GitHub's own tool forwards the exact bytes (signatures hold), needs no third party and no inbound port, and the admin token stays in Christopher's account | smee.io (re-encodes the JSON, so signatures can break, and a third party sees every delivery); a public tunnel (inbound exposure); polling only (minutes of delay) |
| D26 | The ops store is PostgreSQL in a container under `lmops`; each operation opens one short connection (psycopg) | One shared truth for every process and, later, every server copy; nothing to reconnect after a restart; traffic is a few writes a minute | SQLite (one machine only, and item 17 runs two server copies); a pooled connection per process (more state for no gain at this volume) |
| D27 | The freeze switch and the write budgets are checked by every server, in the access middleware, before any write; fail closed | Can't be forgotten in a grant; agents can't skip them; a store outage stops writes, not reads | `when: [freeze_off]` on each write grant (easy to miss in a new grant); budgets counted by the agents (they could be wrong or lie) |
| D28 | The dispatcher holds no keys and starts each handler as its own process with numbers only from the event; the poller is an MCP client with a read-only identity | An event can't make the dispatcher act as an agent or run anything but a known handler; the poller needs no GitHub credential | One process running every agent (one compromise reaches every key); the poller calling GitHub with a server's App key |
| D29 | Approvals are GitHub environment reviews on a dispatched workflow run; the server verifies the run itself, and the ops store only remembers which run holds which request and which were used | GitHub records who approved what; Christopher already uses it on his phone; nothing in the store can make an unapproved run count | A notification button calling back into the server (an inbound endpoint and its own sign-in); approvals as rows in the ops store (anything that can write the store could approve); PR reviews (they approve code, not an action on a target) |
| D30 | The server works out every fingerprint from GitHub's current state; callers name only the action and the target | An approval for one commit can't be used for another; a new commit or run attempt voids it by itself | The caller passes the fingerprint (it could be wrong or lie); approvals per target only (a new commit would ride on an old approval) |
| D31 | One approval allows one call; it is marked used (a row keyed by the run) after the freeze and budget checks pass, before the call runs | A replay can't repeat an action; a frozen or over-budget call doesn't waste the approval; two simultaneous calls can't both use it | Valid for any number of calls for 24 hours (a loop could repeat a destructive action); marked after the call (both of two simultaneous calls would pass) |
| D32 | The money risk factor covers all of `services/`, `models/` and `schemas/` (auth files count as auth) | New money logic arrives in new files (PR #11's `late_fees.py`); a false alarm costs a click, a miss lets an unreviewed money change through | A list of today's money files (misses new ones) |
| D33 | The console's writes need an approval for their exact target; agents' routine writes don't | The console runs a general model on whatever is pasted or read (logs, PR text), so it's the easiest to steer; agents' writes are narrow, budgeted and checked by the server | The console writes freely because it is "Christopher" (one injected instruction could act); every agent write approved (dozens of clicks a week, and approvals stop being read) |
| D34 | Database passwords reach containers as read-only files (`POSTGRES_PASSWORD_FILE`); Terraform only checks that they exist | No password in a container's environment, `docker inspect`, Terraform's state, a plan or CI's logs (CI checks each) | Passwords as sensitive Terraform variables (the state stores them in plain text); Docker secrets (Swarm only) |
| D35 | The ops store's volume is imported; its hand-made container is retired and recreated by Terraform | The data stays where it is; the old container's environment holds the password, which importing it would copy into the state and print in the plan | Importing the container (password in state and plan); a new volume and a restore (needless risk to the data) |
| D36 | State in Terraform's local backend, outside the repository, in the account that applies it (`lmops` for platform, Christopher for governance), with 30 dated backups | One laptop and one operator: no extra account or credential; agents never reach the governance state; file locking covers one machine | A hosted backend (another account and credential for one laptop); the state in the ops store's PostgreSQL (the platform manages that very database) |
| D37 | CI applies the platform to the runner's own Docker on every pull request and checks the result; governance is only validated in CI | Import mistakes, perpetual diffs, leaked passwords and lost data show up before the laptop; no credential that could change GitHub settings reaches CI | Validation only (misses what only an apply shows); a plan against the laptop (CI would need a way into it) |
| D38 | Deployments are rows in the ops store; a unique index on running rows is the deploy lock; the desired state is the newest successful deployment | The lock survives restarts and can't be held twice (PostgreSQL refuses the second row); the history and the desired commit are where the other servers and agents can read them; a crash leaves a row that the next plan marks interrupted | A lock file (lost or stuck on a crash, invisible to other servers); Docker labels only (no history, no lock) |
| D39 | The server speaks the Docker Engine API over `lmops`'s socket with its own small client | No shell commands, so nothing to inject; structured answers instead of parsed text; no new dependency (the HTTP library is already used) | The `docker` CLI in a subprocess (text parsing, argument injection); the Docker SDK for Python (a synchronous dependency) |
| D40 | A deploy keeps the old containers, stopped, as `-previous` until the new version passes the smoke test; any failure after the switch puts them back by itself; migrations aren't reverted | The revert is a rename and a start: fast, and it needs nothing from GHCR; the deployment records why it failed | Blue-green on two ports (needs the load balancer of item 17); recreating the old containers from their images (slower, more steps that can fail); reverting migrations (can destroy data) |
| D41 | Deploy approvals are asked for by `cicd` (it holds the App that can start the approval workflow) and verified by `containers` with its own read-only App; they are needed for a first deploy, a commit not on `master`, a risk score at the threshold, unrelated history, and every rollback | Routine green builds of `master` deploy without a click; anything unusual waits for Christopher; the containers server can't start workflows, only read them | Every deploy approved (approvals stop being read); none (a branch commit or a risky migration could ship unseen); giving `containers` write access to Actions |
| D42 | The smoke test logs in as a staging-only user and reads fake data; a script seeds that data only into an empty database and refuses to run unless `APP_ENV=staging` | Health endpoints miss bugs that only show with data; the seed can't run against a real database by mistake, and no real borrower data is needed | Health endpoints only; a copy of real data (forbidden by the data rules) |
| D43 | Staging runs only images CI built and published, by commit tag; images for a branch are published only by a manual CI run with `publish_images` | What runs is what CI tested; branch images exist only when someone asks for them, and deploying one still needs an approval (D41) | Building on the laptop (not the tested image); publishing every branch (untested code always deployable, GHCR clutter) |
| D44 | The deployment agent has no risk logic of its own: it follows the containers server's plan (blockers, approval reasons) | One source of truth for what may deploy; the agent can't disagree with the server that enforces it | The agent scoring risk with `assess_change_risk` and deciding (two answers that can drift apart) |
| D45 | An approval decision comes back as an event: the approval run's completion becomes `approval_decided` (webhook or poller), which starts the agent again; it acts only on approvals it asked for | No agent waits hours for Christopher; nothing extra polls GitHub; approvals the console asked for stay Christopher's to use (human-first) | The agent waiting or polling until the approval is decided (holds the dispatcher, times out); re-checking pending approvals on a timer |
| D46 | For a routine deploy, the model takes a second look (a release check) that can only add caution: deploy or ask_human. It reads the plan, with commit titles as untrusted data, and gets no tools; without an answer, the rules decide | File-based risk scores miss intent ("needs a data fix first"); routine deploys still ship without a click; prompt injection in a commit message can at worst cause an approval request | No model (intent unexamined); a model that can override the rules (unsafe); failing closed when the model is unavailable (an outage turns every deploy into an approval, and approvals stop being read) |
| D47 | Blockers that clear by themselves (a deploy running, CI or images not ready, a freeze) end the agent's run with exit 1, and the dispatcher retries after 1 and 5 minutes | The retry policy stays in one place; the agent never sleeps in a handler slot | The agent sleeping and re-planning on its own (blocks other events; a second retry policy) |
| D48 | Everything Prometheus scrapes runs in a container on a Docker network it shares with Prometheus: staging's backend, the blackbox exporter, Grafana. Only Prometheus and Grafana publish ports, on 127.0.0.1 | Rootless Docker keeps containers off the host's loopback, so a target published on the host can't be scraped anyway; unpublished targets can't be read or faked by other local processes | Host networking for Prometheus (gives up the network isolation of rootless Docker); publishing every target on 127.0.0.1 (more open ports, and still unreachable from the container) |
| D49 | The backend serves metrics only when `METRICS_PORT` is set, on that port and not the API's, on 127.0.0.1 unless `METRICS_ADDR` says otherwise (staging's container listens on its own interfaces, port unpublished). Labels use the route template, never the raw path | A proxy in front of the API can't expose metrics by accident, and nothing listens by default; no borrower or loan ID reaches a label, and the number of series stays bounded | `/metrics` on the API port (exposed with the API unless every proxy blocks it); raw paths as labels (IDs in metrics, unbounded series) |
| D50 | Monitoring configuration lives in the repository and is mounted read-only. A hash of each container's configuration is a label, so a change replaces the container (Prometheus keeps its data in a protected volume). Dashboards and the data source are provisioned and can't be edited in Grafana. CI checks the configuration and unit-tests every alert rule | What runs is what was reviewed and tested, and a change is applied whole or not at all; dashboards can't drift from Git | Reloading Prometheus over its API (needs `--web.enable-lifecycle`, which lets any local process reload or stop it); dashboards edited in the UI (drift, never reviewed); untested rules (an alert that never fires is found during an outage) |
| D51 | Grafana reads its admin password from an owner-only file, so it runs as root inside its container, which rootless Docker maps to `lmops`. It makes no calls to grafana.com (no update checks, usage reports, plugin installs or news) and allows no sign-up or anonymous access | The password never enters an environment variable or the Terraform state (as in D34); root in that container can do no more than `lmops` already can; nothing leaves the laptop | The password in an environment variable (readable with `docker inspect`, kept in the state); a group-readable password file for Grafana's own user; Grafana's defaults (calls home, installs plugins) |
| D52 | The `cicd` server computes the CI metrics from GitHub's run history over fixed windows (the last 7 days, the 7 before) in one read tool, `get_ci_metrics`; Prometheus gets gauges, not a counter per run | The laptop sleeps and Prometheus started empty: counted runs would go missing, while GitHub keeps the history, so every export is right again; one call per export is one audit line; the credential stays in the server | Counters incremented per run (runs while the laptop sleeps are lost, history starts empty); the exporter calling GitHub itself (another credential); a `get_pipeline_status` call per run (an audit line each) |
| D53 | A metrics exporter with its own read-only identity, started by the dispatcher every 5 minutes, writes Prometheus text files that node_exporter's textfile collector serves on the monitoring network; files are replaced whole, owner-only, read by node_exporter as root in its container (`lmops` on the host) | Containers can't reach the host's loopback (D48), so a file crosses the boundary instead of a port; no new open port; node_exporter reports each file's age, so a stalled exporter raises an alert; monitoring keeps running during a freeze | Pushgateway (any local process could push fake numbers, and it keeps old values forever); an HTTP exporter on the host (unreachable from the containers); host networking for Prometheus |
| D54 | Every attempt counts toward the success ratio (a rerun that passes is one failure and one success); the objective (95% over 7 days) applies to master only; `test/` branches are left out; branch names never become labels (`master` or `branches`) | Flaky tests show instead of hiding behind a passing rerun; failures on pull requests are normal work; test branches fail on purpose; labels stay bounded | Counting only each run's final result (hides flakiness); one objective for every branch (always broken during development); a label per branch (unbounded series) |
| D55 | Delivery metrics come from the ops store's deploy history joined with master's CI runs: lead time from the commit to running on staging; change failure rate = (reverted deploys + rollbacks) / deploys that reached staging; time to restore = how long a reverted deploy's version ran | The deploy history is the record of what ran on staging; the CI runs give the commit and CI times; with automatic reverts, a failed deploy's time to restore is measurable from its steps | Deploy events from GitHub (deploys don't happen there); waiting for incidents (item 13) before measuring any time to restore |
| D56 | Alert severity labels use the design's four levels: critical, high, medium, low (item 11a's `warning` became high or medium) | Item 12 routes by these levels (urgent push and an incident, push, daily digest, dashboard); one vocabulary for every rule | Prometheus's usual critical and warning (two levels for four routes) |
| D57 | Incidents are issues in the private repository `loan-manager-incidents`, opened only by the `monitoring` server's App after it reads Prometheus's alerts itself: every named alert must be firing (not pending) at critical or high severity. An issue counts as an incident only if the App's bot wrote it and it carries the incident marker; alerts that an open incident already covers make the others join it | GitHub keeps the record and notifies Christopher; another identity, or an issue written by hand, can't pass for an incident, so incident powers (item 13) need a real alert; one outage, one incident | Incidents as rows in the ops store (anything that can write the store could open one); taking the agent's word that an alert fires (threat T2); one incident per alert (two issues for one outage) |
| D58 | Notifications go through ntfy (ntfy.sh unless set otherwise) to a topic kept as a secret file and sent only in request bodies. The server sets the priority and the title's prefix from the severity and kind, redacts the text, keeps only links to the two repositories and the laptop's Grafana and Prometheus, and sends each key at most once per de-dupe window (60 minutes), recorded in the ops store | Pushes reach the phone with no account and no new integration; a confused or manipulated agent can't send a phishing link or a secret, or repeat itself; the record is shared by server copies and survives restarts | Email (slow, no priorities); Slack (another workspace and credential); a self-hosted ntfy (the phone can't reach the laptop); Alertmanager (D11); free text and links from the agent |
| D59 | `query_pipeline_metrics` takes PromQL with bounds: up to 30 days, 500 points per series (the step grows to fit), 30 series, 10 seconds of Prometheus's time | PromQL can't change anything and the metrics hold nothing secret (D49), so the risk is cost, which the bounds cap; agents and the console can ask whatever the dashboards answer | Named queries only (every new question needs a code change); unbounded queries (one careless range can stall Prometheus) |
| D60 | An `observer` role (every read-only tool, doc and rule) is the building block of both the monitor and the operator; the operator no longer inherits the monitor | Inheritance passes on write grants too, and a plain grant wins over `approval: required` (item 8), so inheriting the monitor would let the console notify and open incidents without an approval | The monitoring writes on the operator with `approval: required` (the inherited plain grant would win); every read tool listed per role (each new read tool a policy change) |
| D61 | The monitoring agent runs on the dispatcher's timer every 5 minutes (`monitor_staging`) and works out what changed itself; there's no `alert_changed` event | It must read the alerts anyway, so one place decides what's new; a 5-minute step is fine for one operator (the rules' `for` already waits 2 minutes); item 13's incident agent hears of cleared alerts through the incident (`incident_updated`) | A poller publishing `alert_changed` (planned here first: two places tracking alert state); Alertmanager webhooks (another component and receiver) |
| D62 | The agent keeps no state: the monitoring server's record of notifications is its memory, and each push's key names what it covers (alerts by name and start time, approvals by request ID, security alerts by audit line, the digest by day) | Nothing to get out of step; restarts and two copies behave alike; the server de-dupes on the same keys, so a misjudged run can't repeat a push | A state file per agent; a table of alert episodes |
| D63 | The model only groups new critical and high alerts and words their pushes; rules decide the rest: a critical group always opens an incident, a high group only when the model asks, and the rules group by rule group when there's no answer | Grouping and wording is where judgment helps (one push per cause); what matters stays a rule; quiet runs make no model call | The model choosing severity or routing (it could hide a critical alert); no model (pushes worded from rule annotations only) |
| D64 | The heartbeat comes from the dispatcher: after each monitoring run it posts the run's exit status and summary to a Healthchecks.io check whose ping URL only the dispatcher holds | A monitor can't vouch for itself; the dispatcher reports what the run did, and silence (the laptop asleep, the dispatcher stopped) fails the check from outside | The agent pinging (it could report success while broken, and would hold another secret); a Prometheus watchdog alert (it stops with the laptop) |
| D65 | While frozen, the dispatcher queues no writing timer events, and it pings Healthchecks with a failure saying monitoring is paused | Pushes are writes and would be refused; queued runs would pile up one per slot and all run afterwards; the check going down tells Christopher monitoring is off | Running frozen (every push refused: the same signal, without the reason); exempting notifications from the freeze (a runaway agent could go on notifying) |
| D66 | The `containers` server checks incidents itself: it reads the private incidents repository as `lm-ops-reader`, and an incident counts only if the monitoring server's App opened it, with its marker, and it's open. The policy condition `incident_open` (any such incident open, cached 30 s) gates the grants; the tool checks the named incident again, uncached | The server doing the work verifies, as with approvals (D29); the same rule as the monitoring server's, in shared code; a copied marker or a hand-made issue unlocks nothing (T2) | Asking the monitoring server (a second server's word, and a server-to-server identity); a flag in the ops store (any writer of the store could set it) |
| D67 | A restart is a deployment of kind `restart`: the same row, the same lock, the deployed commit, so it never changes what staging should run; the metrics count only deploys and rollbacks | A restart mid-deploy is refused and the reverse (T16), with no second lock; the record shows next to the deploys | A separate restarts table with its own lock |
| D68 | At most 2 restarts per service per incident, failed ones included | A restart loop is the classic runaway incident agent; after two, a rollback or a person is the next step | No limit beyond the hourly budget (10 writes) |
| D69 | Deploys wait while an incident is open; rollbacks don't. The deployment agent doesn't retry them: the next green `master` deploys | Changing staging mid-incident hides the cause and can make it worse; a rollback is how an incident ends | Blocking rollbacks too; retrying deploys until the incident closes (an incident can last hours) |
| D70 | The incident agent only requests a rollback: `request_rollback` queues `rollback_requested`, naming the newest commit that deployed successfully other than the current one and any rolled back from; the deployment agent asks Christopher and rolls back (item 13b) | Rollbacks stay with the agent that deploys, behind an approval; the server, not the agent, picks the target | The incident agent calling `rollback_application` (deploy powers for the wrong agent) |
| D71 | The monitoring server queues `incident_updated` when anyone but the incident agent adds a timeline entry | The incident agent hears that alerts cleared (the monitoring agent's entry) without waking itself | Polling the incidents repository; an `alert_changed` event (D61) |
| D72 | The incident agent is stateless: each run reads the incident's timeline, the alerts and the deployments, and decides afresh. What it did is its own timeline entries (signed with its identity by the monitoring server) and the deployments that carry the incident's number | The record that Christopher reads is the record the agent works from; a run that crashed or was retried picks up where things stand | Agent state in the ops store (a second record to keep in step) |
| D73 | Rules first, then the model: the rules gather the facts, settle the clear cases (resolved, cleared, handed over, a deployment running, a rollback pending) and list the actions allowed now; the model, which can only read, picks one. An action outside the list is ignored; text aimed at an agent turns any choice into a hand-over. Without a model, the rules restart a stopped app container once, watch a staging that answers again, and hand over the rest | The servers still check every action; the model adds judgment (logs, the runbook's "began with the last deploy") but can't widen what is allowed | The model choosing freely among the incident tools; rules only (no use of the runbooks' judgment calls) |
| D74 | One action, then at most one more in a run: after a restart the agent follows it and checks health; if staging still fails, it decides once more, then the run ends (two failed actions hand over). When staging is back it waits up to 90 s (`LM_OPS_INCIDENT_CLEAR_WAIT_S`) for Prometheus to clear the alerts, then resolves; otherwise the monitoring agent's "Cleared" entry starts it again | Bounded runs inside the dispatcher's 600 s; a restart loop can't happen inside a run or across runs (the server's cap); a quick restore resolves without waiting for the 5-minute timer | Following the incident until it ends (holds the dispatcher for minutes); resolving only on the "Cleared" entry (an extra 5 minutes on every incident) |
| D75 | After a hand-over the incident is Christopher's: the agent takes no more actions on it and only resolves it once the alerts clear | A person working on staging and an agent changing it at the same time is how incidents get worse | Letting the agent keep trying after it asked for help |
| D76 | The post-incident summary has the runbooks' five parts; the agent computes what failed and the time to restore from the record, and the model writes the cause, what was done and follow-ups from the timeline and the deployments. Without a model, or if it finds text aimed at an agent in the record, the rules write them | Numbers come from the record, not from a model; the summary is the record Christopher keeps | A model-written summary throughout (times it could get wrong); no summary |
| D77 | Rollbacks an incident asks for: the deployment agent asks Christopher to approve on `rollback_requested`, rolls back on `approval_decided`, skips a rollback whose incident was resolved meanwhile, and writes each step to the incident (it gets `get_incidents` and `update_incident` on the monitoring server). The containers server links the rollback to the incident from its own `rollback_requested` event for that commit (within the approval window): in the plan and on the deployment record | The incident agent hears of the rollback's outcome through the timeline (D71), including "No rollback: …"; the link comes from a server's record, not from an agent's text; a rollback approved after the incident ended changes nothing | The incident agent following the rollback (it would wait on another agent while the dispatcher runs one handler at a time); putting the incident in the approval's subject (changes every approval fingerprint) |
| D78 | Agents write only to branches they created through the `git` server: `create_branch` records the branch and its creator in the ops store, and `commit_files` and `open_pr` accept only that creator. The merge gate's files are never written by an agent | An agent can propose any change, but never edits Christopher's work in progress, `master` or the rules that review it | Trusting branch names (anyone can push a `feat/` branch); a fork per agent (heavier, and CI on forks runs with fewer rights) |
| D79 | `merge_pr` merges with the branch type's strategy after checking the PR (open, not a draft, not a fork, aimed at `master`, no `ai-flagged`), the gate and every check run, and `check_conflicts`; at risk 3 or more it needs Christopher's approval for the head commit, which it passes to GitHub so a moved branch is refused. The checks run before an approval is looked at | The branch protection still applies on GitHub's side; the server adds the risk rule and the Alembic check that GitHub can't do, and a blocked merge never uses up an approval | Auto-merge in GitHub (no risk rule, no Alembic check); approvals for every merge (fatigue) |
| D80 | A branch cleanup's fingerprint is a hash over `name@commit` for the exact list; `request_approval` (action `cleanup`, target `branches:<n>`, the names) shows each branch and its commit, and `delete_branches` recomputes it from GitHub | Deleting is the one Git operation that loses work; the approval says exactly which commits go, and a push afterwards invalidates it | A fingerprint over names only (a branch that moved would go with work Christopher never saw); an approval per branch (fatigue) |
| D81 | Release tags are annotated tags `staging-YYYY.MM.DD.N` on commits on `master` that deployed to staging successfully (the ops store's deployments), with the deployment in the message; a commit keeps its first tag | Tags mean "this ran on staging"; nothing tags an untested commit | Semantic versions (no releases to number yet); tagging every merge |
| D82 | Item 14a's tools go to the deployment agent (its write budget from 6 to 12 an hour, since a pull request alone is three writes), the console gets `merge_pr` and `delete_branches` with an approval each, the PR review agent `check_conflicts`, and the observers the two read tools. The new GitHub permissions (Contents write, Actions read) get token scopes of their own | Least privilege per job; the review tools keep working while the App's new permissions wait to be accepted | One token with every permission (a missing permission would break the reviews too) |
| D83 | The deployment agent tags each commit it deploys successfully with `create_release_tag`, right after the deployment succeeds; a tag that can't be made is a note in its report, not a failed run. Rollbacks and the console's deploys aren't tagged | The tag records what ran on staging, made by the agent that knows; the deploy already happened, so a retry for the tag alone would only redo work | Tagging inside the containers server (it has only a read-only App); tagging every merge (untested commits) |
| D84 | Once a week (`clean_branches`, remembered in the ops store across dispatcher restarts) the deployment agent proposes the merged branches and finished `test/` demos from `list_stale_branches`, minus `LM_OPS_CLEANUP_KEEP`, as one cleanup approval. The cicd server keeps the names with the request (schema 7) and `check_approval` returns them; on Christopher's approval the agent deletes exactly those, and the git server rechecks each branch's commit (D80). A changed list deletes nothing; a "no" stands for that list; a missed approval event is finished by the next weekly run | Deleting work is a person's decision, so the agent only proposes what is already on `master` or was a demo, and only one list a week reaches Christopher | Daily runs (an approval a day when one is ignored); proposing quiet unmerged branches too (one "no" would block the whole list); deleting without an approval |
| D85 | `get_repo_health` on the git server: open pull requests (drafts, flagged, conflicts from GitHub's test merge for the 20 oldest, the oldest's age), merges in 7 days and the 7 before, time to merge over 30 days, commits on `master` in 7 days, branches and stale ones by kind, release tags and commits since the newest. Annotated tag targets are cached (tags never change) | One read the dashboard, the digest and the console share; computed on demand from GitHub, like the CI metrics (D52) | A separate repository-metrics service; counting from webhooks (missed while the laptop sleeps) |
| D86 | The metrics exporter writes `repo.prom` from `get_repo_health` every 5 minutes (role `exporter` gains it); Grafana dashboard Repository (`lm-ops-repo`); rules FlaggedPullRequestOpen (medium: the digest) and UnreleasedCommits (low: master ahead of the newest release for a day) | The textfile path of D53 needs no new container; severities follow D56, so nothing here pushes at night | Alerts on PR age or stale branches (they would fire for weeks on purpose-built demo branches) |
| D87 | The monitoring agent's daily digest gets one repository line from `get_repo_health`; quiet branches with unmerged work are named there for Christopher to decide | The stale-branch report reaches him without another notification; the cleanup approval itself is pushed like any approval (item 12b) | A weekly report push; a dashboard only (the digest is what he reads) |
| D88 | An apply's approval is bound to the SHA-256 of the saved plan file (its first 40 characters, the length of a commit). The `iac` server records the hash when it saves the plan, `cicd` shows the recorded changes and uses the hash, and `iac` hashes the file again before applying it, once | What Christopher read is what runs; a changed file, a changed record or another plan has another hash. Terraform itself refuses a saved plan once the state has moved | Approving "the platform at commit X" (the real state can change between the plan and the apply); trusting the record in the store |
| D89 | Plans, drift and state are shown as addresses, actions and attribute names; values only when plain, not sensitive to Terraform, not environment or command line, and redacted | The plan and the state hold every setting of every container; an agent needs to know what changes, not all of it | Returning Terraform's text output; redaction alone |
| D90 | A platform apply is a deployment of kind `apply`: same table, same lock. Deploys, rollbacks and applies exclude each other; an open incident doesn't block an apply | An apply can restart staging's database in the middle of a deploy (T16); restoring a container can be how an incident ends | A second lock (two locks can be taken in different orders); blocking applies during incidents, as deploys are (D69) |
| D91 | Governance drift is a plan from no state: the import blocks read what GitHub has, signed in as `lm-ops-reader`, and anything but an import is drift. Extra deployment branches are compared by the server | Christopher's state and credentials stay in his account, and the token can't change what it checks. GitHub hides the ruleset's bypass list from it, so the answer gives the ruleset's last edit date instead | Copying the governance state to `lmops`; comparing by hand-written API calls for each setting |
| D92 | The server compares each container's networks with its configuration itself | The Docker provider records a container's networks but doesn't compare them, so attaching one to staging's network by hand would be invisible | Trusting "No changes" |
| D93 | Only configuration that is committed, on `master`, and as new as `master`'s can be approved or applied | The containers mount files from the checkout, and an apply should be what was reviewed; pulling stays Christopher's step | Applying whatever the checkout has; the server pulling by itself |
| D94 | Two hourly timers instead of the daily drift check first planned: the monitoring agent compares and alerts, the deployment agent proposes the fix. Governance drift, and platform drift no plan can fix, are pushed as security alerts; the rest reaches Christopher as an approval request | A weakened merge gate shouldn't go unnoticed for a day, and a comparison costs seconds. Each agent does its own job, without one starting the other | Daily checks; the iac server queueing an event from a read-only tool |
| D95 | The deployment agent asks about a change once. A hash over every value that differs, the hidden ones included, says whether it is the same change; the iac server finds the last plan with that hash and its request. A "no" stands until the hash is another one | Every plan has a new number and file hash, so without this the agent would replace its own open request every hour, and ask again after a "no" | Comparing the values that are shown (two changes of a hidden setting would look alike); a list of refused changes kept by the agent |
| D96 | No model in platform work | Every apply needs Christopher's approval whatever a model thinks, and the approval page shows the plan itself | A release check as for deploys (D46), which decides only whether to ask |
| D97 | The drift watch is stateless, like the 5-minute runs (D62): the key of the newest notification says what Christopher knows, and names the ruleset edit that message covered | An edit made while a check runs is still reported next time; a time of sending would hide it | Comparing the edit date with the time of the last message |
| D98 | Each connection lives in a task of its own, apart from the agent's job | When a connection breaks, the MCP library cancels the task that opened it. That was the job itself, so no agent could react to a server that stopped | Catching the cancellation in every agent |
| D99 | A read is repeated whatever went wrong; a write only when the connection was refused, so nothing was sent. The server's own `read_only_hint` tells which is which, and a tool it doesn't list counts as a write | A write whose answer was lost may have run: a second deploy or a second comment is worse than an error. The agent's next run looks at the real state | Repeating writes with idempotency keys on every tool |
| D100 | One circuit breaker per server in a small file that all processes of `lmops` share; after a pause, `/healthz` decides whether calls may go out | Every job is a new process, so a breaker in memory would always start closed. The file needs no server and no store, either of which may be what's down | In memory; in the ops store |
| D101 | An event whose server is unavailable (the agent's exit code 75) is held for up to a day and its attempts don't count | Three tries in six minutes gave up on work only because a server was being updated | More attempts for every failure, also those that will never work |
| D102 | The monitoring agent checks every server every 5 minutes and pushes once when one hasn't worked for 10 | Held work must not wait unseen, and nobody calls some servers for hours. A restart isn't worth a push | An alert rule in Prometheus (the servers have no metrics until item 17) |
| D103 | The tool list isn't kept between jobs | Measured: listing takes 8 ms, starting an agent about 600. A stale list would hide new tools and check answers against old schemas | A file cache with a time limit |
| D104 | Every GitHub read is conditional: the ETag and body of the last answer are kept in memory (32 MB at most), per address, format and token scope | Measured: "not modified" takes about half the time of a full answer and GitHub doesn't count it. It's always right, unlike a longer cache lifetime, which would also save requests but show old data | Longer lifetimes; webhooks that clear the cache |
| D105 | Independent GitHub requests go out together, at most 10 at a time per server | The slowest tools spent their time waiting for one request after another. GitHub asks clients not to send too many at once | One GraphQL query per tool (a second API to secure and test) |
| D106 | Callers that miss the same cached value at the same moment share one fetch; a write in the meantime discards it | One event can wake several agents, and ten of them made 60 requests where 6 would do | Locks around the cache, which would make other keys wait |
| D107 | When GitHub says stop, the server sends nothing until the time it named | More requests only prolong the block. Cached answers, marked stale, go on working | Retrying with growing waits |
| D108 | Long-running processes keep up to 4 store connections, without a pool library. A connection whose first statement fails is replaced | A new connection costs 7 ms, most of it the password check; the first statement is the test that it still works | `psycopg_pool` (a new dependency with background tasks for a few connections); testing each connection with an extra query |
| D109 | A token bucket per identity and server in the ops store, 60 calls a minute, checked before the policy. Without the store it's counted in memory | It stops a loop within a second and leaves room for a job's burst. In the store, because two copies of a server must share it. Reads have to work without the store, so unlike the write budgets it doesn't fail closed | Only in memory (each copy would allow 60); a fixed window (120 calls around the turn of a minute) |
| D110 | Latency figures come from the audit logs | Every call is there with its duration since item 4, so there is a "before" too, and nothing new runs in the servers. Prometheus metrics per tool come with item 17's alerts | A histogram in each server now |
| D111 | The load test runs two versions of the real servers against a stand-in GitHub | The same network for both, no use of the real limit, and it can say stop on demand. The servers have no setting for GitHub's address, because one could send the token elsewhere; the test replaces it in its own process | Testing against GitHub; replaying recorded answers inside the process, which would leave HTTP out |

Each decision gets an ADR in `docs/adr/` when its item is built.

## 12. Build order

1. Design the system and its safe ground
2. Turn the release checklist into a CI pipeline
3. First server: `cicd`, read-only
4. Identities, roles, audit trail, redaction
5. Pipeline failures: the incident agent's first job
6. `git` server (review) and PR review agent
7. Event queue, budgets and freeze switch
8. Approval gates bound to fingerprints
9. Staging platform as code
10. `containers` server and deployment agent (reported as 10a, the server and deploys, and 10b, the agent)
11. Observability stack (reported as 11a, Prometheus, Grafana and staging alerts, and 11b, CI and delivery metrics)
12. `monitoring` server and monitoring agent (reported as 12a, the server, and 12b, the agent)
13. Incident agent for staging incidents (reported as 13a, the incident-only powers on the servers, and 13b, the agent)
14. Git operations
15. `iac` server: plan, apply, drift (reported as 15a, the server, and 15b, the agents that use it)
16. Resilience and performance (reported as 16a, the agents when a server fails, and 16b, the servers under load)
17. Servers as production services
18. Disaster recovery
19. Testing and validation

## 13. Course mapping

| Lesson | Where it shows up |
|---|---|
| Understanding MCP Architecture in DevOps Context | Sections 2 and 10; item 1 |
| MCP Server Design Patterns for Infrastructure | Sections 4.1 and 4.5; items 3, 10 |
| Security and Access Control in MCP | Sections 5, 6, 7; items 4, 13 |
| MCP Client Configuration and Connection Management | Section 8; items 7, 16a ([`resilience.md`](resilience.md)) |
| Approval Workflows and Human-AI Collaboration | Sections 3 and 5.4; items 8, 10b |
| MCP Integration with CI/CD Platforms | Section 4.2; items 2, 5 |
| Building Intelligent PR Review Agents | Section 4.3; item 6 |
| Pipeline Monitoring and Alerting Integration | Section 4.4; items 11, 12 |
| Automated Git Operations via MCP | Section 4.3; items 14a and 14b ([`git-operations.md`](git-operations.md), [`repo-health.md`](repo-health.md)) |
| Infrastructure as Code with MCP Integration | Section 4.6; items 9, 15 |
| Performance Optimization and Monitoring | Sections 8 and 9; item 16b ([`performance.md`](performance.md)) |
| Production Deployment and Operational Excellence | Section 9; items 17, 18 |
| Testing and Validation Strategies | Section 10; item 19 |

## 14. Limitations

- **One laptop.** Two copies of a server show how failover works, not real availability. Staging and monitoring stop when the laptop sleeps; the external heartbeat reports it.
- **One approver.** The course's escalation levels collapse to re-notify, then expire.
- **Terraform state on one disk.** The platform and governance states and their backups live on the laptop until item 18 keeps copies elsewhere.
- **Starting a workflow can't be pinned to a commit.** GitHub's `workflow_dispatch` takes a branch, so a push in the moment between the approval check and the dispatch would run CI on the new commit. Merges (item 14) pass the approved SHA to GitHub, which refuses if the head moved.
- **Stand-ins for the course's examples:** GitHub Actions for Jenkins, Docker for Kubernetes, a private GitHub repo for an incident platform such as PagerDuty.
- **More than a one-person app needs.** It's built this way to practice the patterns; a real solo setup would use two or three servers.

## 15. Open questions

- Which load balancer to use (item 17). (The webhook relay was settled in item 7: D25; how to export CI metrics in item 11b: D52 and D53.)

## Glossary

- **Fingerprint:** a hash or ID naming exactly what an approval covers.
- **Contextual authorization:** permissions that depend on current conditions, such as an open incident.
- **Drift:** real infrastructure differing from its Terraform definition.
- **Freeze switch:** one setting that blocks every agent write.
- **Idempotent:** safe to repeat; a second identical call has no extra effect.
- **Capability abstraction:** exposing safe, high-level actions instead of raw APIs.
