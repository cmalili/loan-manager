# Staging deploys: the `containers` server (item 10a)

The `containers` server runs staging's backend and frontend under `lmops`'s rootless Docker. It reports their status, logs and health, backs up staging's database, and deploys a commit's images with checks at every step. If the new version fails its health gate, the previous one comes back by itself.

Lesson: MCP Server Design Patterns for Infrastructure (capability abstraction, idempotency and state, safety checks, error handling, long-running operations). Design: [section 4.5](design.md#45-containers-container-orchestration), decisions D38 to D43. The deployment agent, which deploys green builds of `master` on its own, is item 10b ([`deployment-agent.md`](deployment-agent.md)). The incident-only actions (restarts and rollback requests during an incident), the runbooks, and deploys waiting while an incident is open are item 13a ([`incident-powers.md`](incident-powers.md)); the agents that use them are item 13b ([`staging-incidents.md`](staging-incidents.md)).

## What it does

| Tool | What it does | Who may call it |
|---|---|---|
| `get_service_status` | Each container's state, health and commit, against the desired commit (the last successful deployment) | Monitor, deployer, incident agent, console |
| `get_service_logs` | Recent logs of `backend`, `frontend` or `database`: at most 200 lines and 32 KB, redacted | Monitor, incident agent, console |
| `check_health` | `/health`, `/ready`, the frontend's login page, then the smoke test | Monitor, deployer, incident agent, console |
| `plan_deploy` | What deploying (or rolling back to) a commit would do: its blockers, whether Christopher must approve, the commits and files that would change | Monitor, deployer, console |
| `deploy_application` | Starts a deployment and returns its ID at once | Deployer (approval when the plan says so); console (always an approval) |
| `get_deployment_status` | A deployment's steps and result, or the recent ones | Monitor, deployer, incident agent, console |
| `rollback_application` | Redeploys an earlier commit that was once deployed successfully | Deployer and console, each with an approval |
| `backup_database` | `pg_dump` of staging into `~lmops/.local/share/lm-ops/backups/staging` | Deployer |
| `restart_service` | Restarts `backend` or `frontend` during an open incident, at most twice per service per incident (item 13a) | Incident agent, while an incident is open |
| `request_rollback` | Asks the deployment agent to roll back to the last good commit (item 13a) | Incident agent, while an incident is open |

Resources: the staging runbooks (`containers://runbooks/...`), with a prompt for each (item 13a).

No tool takes a container name, an image or a command: the server knows what staging is made of (`ops/servers/containers/staging.py`) and only touches its own two containers. The database, its network and the ops store belong to Terraform ([platform](platform.md)).

The backend it starts serves Prometheus metrics on port 9100 inside the container (`METRICS_PORT=9100`, `METRICS_ADDR=0.0.0.0`). That port is never published: Prometheus reaches it over `lmops-staging` (item 11a, [monitoring](monitoring.md)). A deploy made by a server started before item 11a has no metrics until the next deploy.

### A deployment

```mermaid
flowchart TD
    P["plan_deploy<br/>blockers? approval needed?"] -->|blockers| X["refused: CONFLICT<br/>no approval used"]
    P -->|approval needed, none| A["refused: APPROVAL_REQUIRED<br/>request_approval on cicd"]
    P -->|ok| L["take the deploy lock<br/>(a row in the ops store)"]
    L --> B["back up the database"]
    B --> PU["pull both images by commit"]
    PU --> M["alembic upgrade head<br/>(one-off container)"]
    M -->|fails| F1["failed: nothing switched"]
    M --> S["smoke-test user; fake data if empty"]
    S --> SW["switch: old containers kept as -previous"]
    SW --> R["wait for /ready and the frontend"]
    R --> SM["smoke test: log in, borrowers,<br/>overdue loans, dashboard"]
    SM --> OK["succeeded: remove -previous"]
    R -->|fails| RV["revert: -previous back,<br/>failing backend's last log lines kept"]
    SM -->|fails| RV
    RV --> RD["reverted"]
```

Each step is saved to the deployment's record as it runs, so `get_deployment_status` shows progress, and a deployment cut short by a restart is marked `interrupted` (and any old containers it had set aside are put back) the next time someone plans a deploy.

**Blockers** refuse the call before anything happens: CI for the commit not `success`; either image missing in GHCR; writes frozen; a deployment running; for a deploy, a commit older than the deployed one (going back is a rollback); for a rollback, a commit never deployed successfully, or the one deployed now.

**Christopher approves** (D41) a first deploy, a commit not on `master`, a change whose risk score reaches the threshold (3: a migration, auth, money, CI, policy or Terraform), history unrelated to the deployed commit, and every rollback. Routine green builds of `master` need no click. The approval is for the exact commit: `request_approval` on `cicd` with action `deploy` or `rollback` and target `commit:<full SHA>`. Its summary in GitHub shows the commit deployed now, CI, and the risk of the changes in between. The containers server checks the approval with GitHub itself, through its own read-only App, and uses it once.

**Migrations stay.** A revert or a rollback puts older images back on the migrated database: migrations must add before they remove. The deployment record says when new migrations stayed.

### Fake data and the smoke test

Staging holds fake data only. After migrations, every deploy makes sure the smoke-test user exists (`smoke@staging.loan-manager.invalid`, an admin, password in `~lmops/.config/lm-ops/staging-smoke.password`). If the database has no borrowers, `backend/scripts/seed_staging.py` adds eight fake borrowers, six loans in different states, payments and overdue installments, through the same services the API uses. The script refuses to run unless `APP_ENV=staging`.

The smoke test logs in as that user and reads the borrowers (the fake ones must be there), the overdue loans and the dashboard, like a person opening the app. It catches what health endpoints can't: bugs that only show with data.

## Set it up

### 1. The GitHub App `lm-ops-reader` (in your browser)

1. Open https://github.com/settings/apps/new
2. **GitHub App name:** `lm-ops-reader`. **Homepage URL:** `https://github.com/cmalili/loan-manager`.
3. **Webhook:** untick **Active**.
4. **Repository permissions:** **Actions** Read-only, **Contents** Read-only. **Metadata** becomes Read-only by itself. Leave everything else at No access.
5. **Where can this GitHub App be installed?** Only on this account. Then **Create GitHub App**.
6. Note the **App ID** at the top of the next page.
7. **Private keys** > **Generate a private key**: a `.pem` file downloads.
8. **Install App** (left menu) > **Install** > **Only select repositories** > `loan-manager` > **Install**.
9. In your terminal, move the key to `lmops`:
   ```bash
   sudo install -o lmops -g lmops -m 600 ~/Downloads/lm-ops-reader.*.private-key.pem /home/lmops/.config/lm-ops/lm-ops-reader.pem
   rm ~/Downloads/lm-ops-reader.*.private-key.pem
   ```

### 2. Update and the ops store (as `lmops`)

```bash
sudo machinectl shell lmops@
```
```bash
cd ~/loan-manager
git pull --ff-only
~/.local/share/lm-ops/venv/bin/python -m ops.events init
```

Expected: `Ops store schema 3: applied step(s) [3].` (the deployments table).

### 3. Staging's secrets (as `lmops`)

```bash
(umask 077; python3 -c "import secrets; print(secrets.token_hex(32))" > ~/.config/lm-ops/staging-auth.secret)
(umask 077; python3 -c "import secrets; print(secrets.token_hex(16))" > ~/.config/lm-ops/staging-smoke.password)
ls -l ~/.config/lm-ops/staging-*
```

Three files, each `-rw-------`: the database password (item 9), the backend's signing key and the smoke-test user's password. Don't change the smoke password after the first deploy: the user is created once, and a new password would fail every smoke test (and so revert every deploy).

### 4. Configure, check and start the server (as `lmops`)

With your App ID:

```bash
cat > ~/.config/lm-ops/containers.env <<'EOF'
LM_OPS_CONTAINERS_APP_ID=123456
LM_OPS_CONTAINERS_APP_KEY_FILE=/home/lmops/.config/lm-ops/lm-ops-reader.pem
LM_OPS_IDENTITIES_FILE=/home/lmops/.config/lm-ops/identities.json
EOF
~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env --check
```

Expected, line by line: `Docker: OK.` with the version and `unix:///run/user/.../docker.sock`; `Staging database: running (healthy).`; `GitHub (github-app): OK. Latest CI on master: success at ...`; `GHCR: backend, frontend image(s) for ...`; `Ops store: OK. Deployed: nothing yet.`; `Staging secrets: OK (3 files, readable only by you).` A `FAILED` line names the problem and the fix. Then start it, and leave it running in this shell (port 18104):

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
```

Other settings have defaults: the Docker socket (`LM_OPS_CONTAINERS_DOCKER_HOST`), the backup folder and how many backups to keep (20), how long to wait for `/ready` (180 s), and the App whose runs count as approvals (`LM_OPS_APPROVAL_APP_SLUG`, `lm-ops-cicd`).

### 5. Restart `cicd` and `git` (as `lmops`)

Ctrl+C in each server's shell, then start each again with its usual command. `cicd` now accepts `deploy` and `rollback` in `request_approval`; both load the new approval code.

### 6. The first deploy (in your own terminal)

Wait until CI for the merge commit on `master` is green (it publishes the images). Then:

```bash
cd ~/loan-manager && git switch master && git pull --ff-only
PY=~/.local/share/lm-ops/console-venv/bin/python
KEY=~/.config/lm-ops/operator-console.key
STAGING="--url http://127.0.0.1:18104/mcp --key-file $KEY"
SHA=$(git rev-parse HEAD)
$PY -m ops.console.call $STAGING call plan_deploy "{\"sha\": \"$SHA\"}"
```

The plan has no blockers and needs your approval: it's the first deploy. Ask for it on `cicd`:

```bash
$PY -m ops.console.call --key-file $KEY call request_approval \
  "{\"action\": \"deploy\", \"target\": \"commit:$SHA\", \"reason\": \"First staging deploy\"}"
```

Open the link it prints, **Review deployments**, tick `staging-approval`, **Approve and deploy**. Then deploy, and follow it:

```bash
$PY -m ops.console.call $STAGING call deploy_application "{\"sha\": \"$SHA\", \"reason\": \"First staging deploy\"}"
$PY -m ops.console.call $STAGING call get_deployment_status '{"limit": 1}'
```

Repeat the second command until the status is `succeeded` (the first pull takes a minute or two). Then `call check_health` reports every check `ok`, and http://localhost:13000 shows the login page.

### 7. Optional: the console

To ask the desktop app about staging, add a third bridge entry with the script from [`cicd-server.md`](cicd-server.md), step 6, changing `lm-ops-cicd` to `lm-ops-containers` (twice) and the port to 18104. Then quit and reopen the app.

## Demo (screenshot 2 for item 10a): a deploy that fails its health gate and reverts itself

The branch `test/health-gate-demo` sorts the borrowers list by phone number. Its CI is green: no test lists borrowers where some have no phone. Staging's fake data has one (borrower 06), so the list fails there with an error 500.

1. **Publish its images.** Open https://github.com/cmalili/loan-manager/actions/workflows/ci.yml > **Run workflow** > branch `test/health-gate-demo` > tick **Also publish this commit's images to GHCR** > **Run workflow**. Wait for it to finish green.
2. **Plan** (your terminal, with `PY`, `KEY` and `STAGING` from step 6):
   ```bash
   git fetch origin
   DEMO=$(git rev-parse origin/test/health-gate-demo)
   $PY -m ops.console.call $STAGING call plan_deploy "{\"sha\": \"$DEMO\"}"
   ```
   No blockers; an approval is needed: not on `master`, and the change touches money code (risk 3).
3. **Approve:**
   ```bash
   $PY -m ops.console.call --key-file $KEY call request_approval \
     "{\"action\": \"deploy\", \"target\": \"commit:$DEMO\", \"reason\": \"Item 10a demo: the health gate\"}"
   ```
   Open the link and approve.
4. **Deploy:**
   ```bash
   $PY -m ops.console.call $STAGING call deploy_application "{\"sha\": \"$DEMO\", \"reason\": \"Item 10a demo: the health gate\"}"
   ```
5. **Watch it fail and revert.** After a minute:
   ```bash
   $PY -m ops.console.call $STAGING call get_deployment_status '{"limit": 1}' | python3 -c '
   import json, sys
   d = json.load(sys.stdin)["deployments"][0]
   print(d["summary"])
   for s in d["steps"]:
       print(s["name"].ljust(8), s["status"].ljust(8), s["detail"])'
   ```
   The status is `reverted`: every step `ok` up to `smoke`, which `failed` with `smoke: borrowers: HTTP 500`; then `revert ok`, with the failing backend's last log lines (a `TypeError`: `'<' not supported` between `NoneType` and `str`). That output is the screenshot.
6. **Staging is back on `master`:** `call get_service_status` says both containers run the `master` commit, in sync. The audit log has the calls: as `lmops`, `tail -n 3 ~/.local/state/lm-ops/audit/containers.jsonl`.

## Day to day

- **What's running:** `get_service_status`; `check_health` for the smoke test.
- **A deployment's progress:** `get_deployment_status` (with `deployment_id`, or the recent ones).
- **Going back:** `plan_deploy` with `kind` `rollback`, then `request_approval` (action `rollback`), then `rollback_application`. It skips migrations. When an incident asked for the rollback (`request_rollback`, within the last 24 hours), the plan names it in `incident` and its summary, and the rollback's deployment record keeps it (item 13b).
- **Backups:** every deploy makes one first; `backup_database` makes one now. Files are `-rw-------` in `~lmops/.local/share/lm-ops/backups/staging`, newest 20 kept. Restoring arrives with item 18.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check`: `Docker: FAILED`, can't connect | `lmops`'s rootless Docker isn't running: `systemctl --user start docker` as `lmops` |
| `Staging database: MISSING` | Apply the platform (item 9, [platform](platform.md)) |
| Plan blocker `GHCR has no backend and frontend image` | CI hasn't published this commit: wait for `master`'s run, or start CI by hand with publish_images (a branch) |
| Plan blocker `CI for ... is running` | Wait for CI to finish |
| Plan blocker `incident #N is open` | Deploys wait during an incident (item 13a). Once it's resolved, the next green `master` deploys |
| `deployment #N is running` and nothing is happening | The server was stopped mid-deploy: the next `plan_deploy` marks it interrupted and frees the lock |
| `APPROVAL_REQUIRED ... already used` | Each approval allows one call: request a new one |
| Every deploy reverts at `smoke: log in` | The smoke password file changed after the user was created. Put the old one back, or ask me for the steps to reset the user |
| A deploy `failed` at `migrate` | The migration's error is in the step. It ran in one transaction, so the database and the running version are unchanged |
| A deploy `failed` after `revert` | Both versions failed: staging needs a person. `get_service_logs`, then a rollback |

## How this maps to the lesson

| Lesson topic | Here |
|---|---|
| Capability abstraction | Eight tools named for what an operator wants (deploy, roll back, check health), none for raw Docker calls; the server owns the steps and their order |
| Idempotency and state | The desired state is the last successful deployment; `get_service_status` compares it with what runs; one deployment at a time, enforced by the database; an interrupted deployment is detected and cleaned up |
| Safety checks | Blockers before anything runs; a backup before every deploy; the smoke test as the health gate; automatic revert; approvals for anything unusual |
| Error handling | Structured errors (`CONFLICT`, `APPROVAL_REQUIRED`, `NOT_FOUND`) with remediation; every failure recorded with its step; a cleanup failure after success never undoes the deploy |
| Long-running operations | The deploy returns an ID at once and runs in the background; progress is saved step by step |
| Least privilege | Its GitHub App reads only; it can't start workflows or approve anything; it touches only its two containers |

## Limits

- **One replica of each service**, so a deploy has a few seconds of downtime between stopping the old containers and starting the new ones. Zero-downtime deploys need the load balancer (item 17).
- **Migrations aren't undone** by a revert or a rollback; restoring a backup arrives with item 18.
- **The approval is checked before the deploy starts**, not again before each step: approving a commit approves the whole deployment.
- **Secrets in the containers' environment.** The backend gets its database URL and signing key as environment variables, visible to `lmops` through `docker inspect`. The tools never return them, and logs are scrubbed of their values.
