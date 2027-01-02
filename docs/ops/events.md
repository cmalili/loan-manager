# Events, write budgets and the freeze switch (item 7)

From this item on, the agents start by themselves. GitHub activity becomes events in one queue, and a dispatcher starts the right agent for each, one at a time. Two checks stand in front of every write on every server: a freeze switch that stops all writes with one command, and hourly write budgets per role.

Lesson: MCP Client Configuration and Connection Management (each agent is an MCP client with its own configuration: identity, key file, server endpoints, timeouts). Design: [section 8](design.md#8-events-and-coordination), decisions D25 to D28.

```mermaid
flowchart LR
    GH["GitHub"] -->|deliveries| RELAY["gh webhook forward<br/>(your terminal)"]
    RELAY -->|"POST, signed"| RX["receiver<br/>127.0.0.1:18110"]
    TIMER["timer, every 2 min"] --> Q
    RX --> Q[("ops store<br/>event queue")]
    POLL["poller<br/>(event-poller)"] -->|"missed events"| Q
    Q --> D["dispatcher"]
    D -->|pr_opened, pr_updated| RA["pr-review-agent"]
    D -->|run_failed| IA["incident-agent-staging"]
    D -->|poll_github| POLL
    POLL -->|read| CICD["cicd server"]
    POLL -->|read| GIT["git server"]
    RA --> GIT
    IA --> CICD
    CICD -->|"each write: freeze, budgets"| Q
    GIT -->|"each write: freeze, budgets"| Q
```

## How it works

**Events.** One queue in the ops store, a PostgreSQL container under `lmops`.

| Event | Source | Priority | Handled by |
|---|---|---|---|
| `run_failed` | webhook (`workflow_run` completed: failure, timed out, startup failure) or poller | 1 | `incident-agent-staging` (`--run-id`) |
| `master_green` | webhook or poller (a `push` run on `master` that passed) | 2 | `deployment-agent-staging` (`--sha`), item 10b ([guide](deployment-agent.md)) |
| `approval_decided` | webhook or poller (a run of `approval.yml` that finished: approved or rejected) | 2 | `deployment-agent-staging`: `--sha --request-id` for deploy approvals, `--rollback-to --request-id` for rollback approvals (item 13b), `--cleanup --request-id` for branch cleanups (item 14b); others are skipped |
| `pr_opened`, `pr_updated` | webhook (`pull_request` opened, reopened, ready for review, new commits) or poller | 3 | `pr-review-agent` (`--pr`) |
| `poll_github` | the dispatcher's timer | 4 | the poller |
| `export_metrics` | the dispatcher's timer, every 5 minutes (`LM_OPS_EVENTS_EXPORT_EVERY_S`) | 5 | the metrics exporter (item 11b, [guide](pipeline-metrics.md)); read-only, so it runs during a freeze too |
| `monitor_staging` | the dispatcher's timer, every 5 minutes (`LM_OPS_EVENTS_MONITOR_EVERY_S`); none while frozen | 2 | `monitoring-agent-staging` (item 12b, [guide](monitoring-agent.md)); no retry, since the next run covers what this one missed. The dispatcher reports each run to Healthchecks.io (below) |
| `incident_opened` | the `monitoring` server, after it opened an incident for firing alerts (item 12a, [guide](monitoring-server.md)); nothing else may publish it | 1 | the incident agent, `--incident N` (item 13b, [guide](staging-incidents.md)) |
| `incident_updated` | the `monitoring` server, when anyone but the incident agent adds a timeline entry, such as the monitoring agent's "Cleared by …" or the deployment agent's rollback (item 13a, [guide](incident-powers.md)) | 1 | the incident agent, `--incident N` (item 13b) |
| `rollback_requested` | the `containers` server, when the incident agent calls `request_rollback` during an incident (item 13a); nothing else may publish it | 1 | the deployment agent, `--rollback-to SHA --incident N`: it asks Christopher to approve the rollback (item 13b) |
| `clean_branches` | the dispatcher's timer, once a week (`LM_OPS_EVENTS_CLEANUP_EVERY_S`); the week's key is looked up in the store, so a restart doesn't queue it twice; none while frozen | 5 | the deployment agent, `--cleanup`: it asks Christopher to approve deleting merged branches and finished demos (item 14b, [guide](repo-health.md)) |
| `check_drift` | the dispatcher's timer, every hour (`LM_OPS_EVENTS_DRIFT_EVERY_S`); the hour's key is looked up in the store; none while frozen | 4 | the monitoring agent, `--drift` ([guide](platform-agents.md)) |
| `plan_platform` | the same timer | 5 | the deployment agent, `--platform`: it asks for an approval of what Terraform would change ([guide](platform-agents.md)) |

- Only `ci.yml` runs become `run_failed` and `master_green` events (`LM_OPS_EVENTS_WORKFLOWS`). Runs of `approval.yml` become `approval_decided`, never `run_failed`, even when a rejection ends them as failed. The `PR flags` workflow fails on purpose while a PR is flagged, and the incident agent shouldn't handle that. Runs from forks are left out too; forks' pull requests still get the review agent.
- Draft pull requests wait until they're ready for review.
- **Keys** say what an event is about: `pr:11:<head sha>`, `run:<run id>:<attempt>`, `master:<sha>`, `approval:<run id>`, `incident:<number>`. A key seen in the last 10 minutes is a duplicate: it's dropped, and the first event's `dup` count goes up. So a webhook and the poller seeing the same commit make one event.
- **Priority**, then age, decides what runs next.
- **Retries:** a handler that fails is retried after 1 minute, then 5. After the third failure the event is parked for you (`log --status parked`, then `requeue ID`).
- **Waiting for a server** (item 16a, [guide](resilience.md)): when a server the agent needs is down, the event is held without counting the attempt, for up to a day, and runs when the server is back.
- **Correlation IDs:** each event gets one (`ev-pr-updated-3f9a…`). The dispatcher passes it to the agent, the agent sends it with every server call, and the servers write it in every audit line. `grep` it across `~/.local/state/lm-ops/audit/` to follow an event end to end.
- **Publishers:** each type lists who may publish it. Only the receiver and the poller can queue GitHub events, so no agent can claim that master is green.

**The webhook receiver** listens on 127.0.0.1 only. It checks GitHub's `X-Hub-Signature-256` (HMAC-SHA256 of the raw body with a shared secret) before it reads anything, and refuses a missing or wrong signature (401), anything that isn't JSON (415) and bodies over 5 MB (413). Each refusal is audited (`events-receiver.jsonl`). If the store is down, GitHub gets a 503 and the poller catches up later.

**The relay** is GitHub's own `gh webhook forward`, which you run in your own terminal (decision D25). It needs no third-party service and opens no inbound port, and the admin token it uses stays in your account, not under `lmops`. It forwards GitHub's bytes unchanged, so the signature still matches. smee.io was ruled out: it re-encodes the JSON, which can break the signature on text like a PR description's HTML comment. The catch is that `gh webhook forward` is a development tool and works only while that terminal is open. Its webhook exists only while it runs.

**The poller** is the fallback. Every 2 minutes the dispatcher queues a `poll_github` event and runs the poller. The poller is an MCP client with its own read-only identity, `event-poller`, and no GitHub credential. It asks `cicd` for recent finished runs (`list_workflow_runs`) and `git` for open pull requests (`list_pull_requests`), and queues what the queue hasn't seen. Its first run only notes the time, so starting the event system doesn't replay today's test runs.

**The dispatcher** takes one event at a time and starts its handler as a separate process. For example: `python -m ops.agents.review --env-file ~/.config/lm-ops/review-agent.env --pr 11 --correlation-id ev-pr-updated-… --json`.

- It holds no keys. It knows only which env file each agent runs with, and each agent loads its own key.
- Only numbers from the event reach the command line (`--pr`, `--run-id`). An event without a valid number is skipped; no shell is involved.
- The handler's environment drops every `LM_OPS_*` variable, so the agent's own env file decides its settings.
- A handler whose env file isn't set is off. Its events are logged and skipped, so the log still shows the routing.

**The freeze switch.** `python -m ops.events freeze on --reason "..."` refuses every write tool on every server, for every identity, with `FROZEN`. The check runs before the policy's budgets and needs no `when:` in the policy. Reads go on. While frozen, the dispatcher still runs the poller, but agent events wait in the queue. An agent whose write was refused mid-run goes back to the queue without losing an attempt. `freeze off` lets them run. The monitoring agent's timer queues nothing while frozen (its pushes would be refused, and the runs would pile up): the heartbeat says it's paused instead (design D65).

**The heartbeat** (item 12b). With `LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE` set, the dispatcher posts each `monitor_staging` run's exit status to that Healthchecks.io check, with the run's summary as the body: `0` is up, anything else marks the check down at once, and so does `paused: the freeze switch is on, so nothing is sent`. No ping for 15 minutes (the check's period and grace) also marks it down, as when the laptop sleeps. The URL is a secret: the file must be owner-only, it never reaches a log or the agent, and the audit line (`events-dispatcher.jsonl`, `"event": "heartbeat"`) records only the exit status and whether Healthchecks answered (design D64). Setup: [`monitoring-agent.md`](monitoring-agent.md), steps 6 and 7.

**Write budgets** are `limits` in `ops/policy.yaml` (design section 8), counted by the servers in the store, per hour:

| Role (identity) | Writes per hour |
|---|---|
| monitor (`monitoring-agent-staging`) | 30 |
| deployer (`deployment-agent-staging`) | 6 |
| incident (`incident-agent-staging`) | 10 |
| reviewer (`pr-review-agent`) | 20 |
| operator, poller | 0 (they have no write grants) |
| all identities together | 50 |

Apart from the budgets, every call counts against a limit per minute ([guide](performance.md#the-call-limit)).

A write over budget is refused with `BUDGET_EXHAUSTED` and `retry_after_s`. If the store can't be reached, every write is refused and reads go on (fail closed). A server that starts without the store says so at startup and in `--check`.

**Client configuration.** Each agent's env file is its MCP client configuration: identity, key file, one endpoint per server (`LM_OPS_CICD_URL`, `LM_OPS_GIT_URL`) and, new in this item, how long to wait for one answer (`LM_OPS_CICD_TIMEOUT_S`, `LM_OPS_GIT_TIMEOUT_S`, default 120 seconds). One connection per server per job carries the agent's key and the job's correlation ID. Retries and circuit breakers come in item 16.

## Set it up

All commands as `lmops` (`sudo machinectl shell lmops@`, then `cd ~/loan-manager`) unless marked "your terminal".

**1. Merge and install.** After merging the pull request:

```bash
git pull --ff-only
~/.local/share/lm-ops/venv/bin/pip install --require-hashes -r ops/requirements.txt   # adds psycopg
```

**2. The ops store.** A password only `lmops` can read, then the container (rootless Docker, port 15432 on 127.0.0.1 only, data in a named volume):

```bash
(umask 077; python3 -c "import secrets; print(secrets.token_hex(24))" > ~/.config/lm-ops/ops-store.password)
(umask 077; printf 'POSTGRES_PASSWORD=%s\n' "$(cat ~/.config/lm-ops/ops-store.password)" > ~/.config/lm-ops/ops-store.env)
docker run -d --name lmops-ops-store --restart unless-stopped \
  -p 127.0.0.1:15432:5432 \
  -v lmops-ops-store:/var/lib/postgresql/data \
  -e POSTGRES_USER=lmops_ops -e POSTGRES_DB=lmops_ops \
  --env-file ~/.config/lm-ops/ops-store.env \
  postgres:16-alpine
rm ~/.config/lm-ops/ops-store.env
```

The password only matters the first time the volume is set up. `--restart unless-stopped`, together with the lingering `lmops` session from item 1, brings the store back after a reboot. Item 9 puts this container under Terraform.

**3. Create the tables** (wait a few seconds after `docker run`):

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.events init
```

Expected: `Ops store schema 1: applied step(s) [1].` and `Ops store: OK (lmops_ops@127.0.0.1:15432/lmops_ops, schema 1). writes allowed (freeze off); 0 write(s) in the last hour.`

**4. Restart the servers** (`cicd`, then `git`, each with Ctrl+C in its terminal). Their `--check` now prints the store line, and it should say OK:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env --check
~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env --check
~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env
```

**5. The poller's identity:**

```bash
python3 ops/common/keys.py new --identity event-poller \
  --out ~/.config/lm-ops/keys/event-poller.key --register ~/.config/lm-ops/identities.json
cat > ~/.config/lm-ops/poller.env <<'EOF'
LM_OPS_AGENT_IDENTITY=event-poller
LM_OPS_AGENT_KEY_FILE=~/.config/lm-ops/keys/event-poller.key
EOF
```

**6. The dispatcher's settings:**

```bash
cat > ~/.config/lm-ops/events.env <<'EOF'
LM_OPS_EVENTS_REVIEW_AGENT_ENV=~/.config/lm-ops/review-agent.env
LM_OPS_EVENTS_INCIDENT_AGENT_ENV=~/.config/lm-ops/incident-agent.env
LM_OPS_EVENTS_POLLER_ENV=~/.config/lm-ops/poller.env
EOF
```

To keep an agent from starting on events, leave its line out. The deployment agent's line (`LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV`) comes with item 10b: [`deployment-agent.md`](deployment-agent.md), step 5.

**7. The webhook secret** (your terminal, as `cmalili`). One copy for the relay, one for the receiver:

```bash
(umask 077; mkdir -p ~/.config/lm-ops-relay && openssl rand -hex 32 > ~/.config/lm-ops-relay/webhook.secret)
sudo install -o lmops -g lmops -m 600 ~/.config/lm-ops-relay/webhook.secret /home/lmops/.config/lm-ops/webhook.secret
```

**8. Start the receiver and the dispatcher,** each in its own `lmops` terminal, and leave them running:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env receiver
~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
```

The dispatcher prints one line per event: where it went and how it ended. Its first poll says `first poll: cursor set to now, nothing replayed`.

**9. The relay** (your terminal, as `cmalili`). Once: the GitHub CLI (`gh --version`; if missing, `sudo apt install gh`), signed in with the scope to manage webhooks, and the extension:

```bash
gh auth login
gh auth refresh -h github.com -s admin:repo_hook
gh extension install cli/gh-webhook
```

Then, whenever you want live events, run this and leave it open:

```bash
gh webhook forward --repo=cmalili/loan-manager --events=pull_request,workflow_run \
  --url=http://127.0.0.1:18110/github --secret="$(cat ~/.config/lm-ops-relay/webhook.secret)"
```

Without it, the poller still finds everything within about 2 minutes.

## Demo (screenshot 2 for item 7)

1. **Events reach the agents.** Push a commit to the test pull request #11. (Ask me, or from a clone: `git switch test/review-demo-2 && git commit --allow-empty -m "test: events" && git push`.) The `pull_request` delivery becomes `pr_updated`, and the dispatcher starts the review agent, which reviews the new head. A few minutes later CI fails as planned: `run_failed` goes to the incident agent, which analyzes the run and escalates it.
2. **The event log:**

   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events log
   ```

   Each row shows the event, its source (`webhook` or `poller`), the handler it went to, how it ended, and how many duplicates were dropped.
3. **Freeze, and a write refused:**

   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events freeze on --reason "item 7 demo"
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.review --env-file ~/.config/lm-ops/review-agent.env --pr 11 --no-ai
   tail -n 1 ~/.local/state/lm-ops/audit/git.jsonl
   ```

   If the head is already reviewed, the agent writes nothing, so push one more empty commit first. The agent reports `post_review_comment failed: FROZEN: Writes are frozen (since ..., by lmops: item 7 demo)`. The audit line has `"outcome":"refused"` and `"error_code":"FROZEN"`. Events that arrive now wait: `log` shows them `queued`.
4. `freeze off`: the waiting events run.

For the report: the `log` table, and the frozen refusal with its audit line.

## Commands

| Command | What it does |
|---|---|
| `python -m ops.events status` | Store, freeze switch, events by status, writes in the last hour per identity |
| `python -m ops.events log [--status parked] [--limit N]` | Recent events and where each went; polls that queued nothing (item 8), metric exports that worked (item 11b) monitoring runs with nothing new (item 12b), and hourly drift and platform runs with nothing to say (item 15b) are hidden |
| `python -m ops.events log --all` | The same, with every poll, export and monitoring run |
| `python -m ops.events log --ids` | Their correlation IDs |
| `python -m ops.events freeze on --reason "..."` / `off` / `status` | The freeze switch and its history |
| `python -m ops.events requeue ID` | A parked event gets three more tries |
| `python -m ops.events manual --server S --did "..." --why "..."` | Records what you did by hand while a server was down ([guide](resilience.md#by-hand-while-a-server-is-down)) |
| `python -m ops.events init` | Create or upgrade the store's tables (safe to repeat) |

`--env-file ~/.config/lm-ops/events.env` goes before the command. The short commands don't need it: the store settings default to the ones above.

## Troubleshooting

| Symptom | Fix |
|---|---|
| A server says `Ops store: NOT USABLE (no password file ...)` | Steps 2 and 3. Until then, reads work and every write is refused |
| `can't reach the ops store at lmops_ops@127.0.0.1:15432` | `docker ps -a --filter name=lmops-ops-store`; `docker start lmops-ops-store`; `docker logs lmops-ops-store` |
| `the ops store has schema version 0` | Step 3 (`init`) |
| Receiver log: `bad or missing signature` | The two secret files differ, or the relay was started without `--secret`. Repeat step 7, restart both |
| Events show `handler review-agent is off` | Its line is missing from `events.env` (step 6). Restart the dispatcher |
| An event stays `queued` with `waiting for a server: ...` | That server is down: `python -m ops.agents.health` shows which. Start it, and the event runs at its next try ([guide](resilience.md)) |
| An event is `parked` | `log --status parked` shows the last error. Fix the cause, then `requeue ID` |
| The poller says `runs: AGENT_KEY_REJECTED` | Step 5's `--register` didn't happen; `keys.py list --identities-file ~/.config/lm-ops/identities.json` |
| `BUDGET_EXHAUSTED` with `scope: identity` | That agent used its hourly budget; something may be looping. `status` shows writes per identity |
| `gh webhook forward` fails with a permission error | `gh auth refresh -h github.com -s admin:repo_hook` |

## How this maps to the lesson

| Lesson topic (MCP Client Configuration and Connection Management) | Here |
|---|---|
| Client configuration files | One env file per agent and for the poller: identity, key file, endpoints, timeouts; `events.env` for the event system |
| Naming clients by function and environment | `monitoring-agent-staging`, `deployment-agent-staging`, `incident-agent-staging`, `event-poller` |
| Authentication per client | Each client's own key; the dispatcher never reads one |
| Connection lifecycle | One session per server per job, opened and closed by the agent, carrying the job's correlation ID |
| Timeouts | Per server, in the client's configuration |
| Managing many clients | The dispatcher starts them by event, one at a time, with priorities, retries and parking |
| Fallback when a channel fails | Webhooks first, the poller when the relay is down |

## Limits

- Everything runs in terminals until item 17 (systemd services and timers). After a reboot, start the servers, the receiver and the dispatcher again. The store container restarts by itself.
- `gh webhook forward` is a development tool: live events only while your terminal runs it. The poller covers the rest within about 2 minutes, but it looks only at the latest 30 runs and pull requests.
- All of this runs as one Linux user, `lmops`, so the separation between the dispatcher and the agents' keys is enforced by the code, not by the operating system. A model can't reach any of it: it only ever gets read-only MCP tools.
- The model spending cap (item 5) is still a file under `lmops`, shared by all agents. The store holds the write budgets.
