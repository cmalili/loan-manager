# The deployment agent (item 10b)

`deployment-agent-staging` deploys green builds of `master` to staging. It runs on events: when CI passes on `master`, and when Christopher decides an approval it asked for. It follows the `containers` server's plan for the commit, asks Christopher when the plan says so, and deploys the rest after a second look by the model. Every rule is enforced by the servers, not by the agent: it can't deploy what the plan blocks, and it can't skip an approval.

Lessons: MCP Server Design Patterns for Infrastructure (an agent built on high-level tools: plan, deploy, status), and Approval Workflows and Human-AI Collaboration (AI-first with human oversight). Design: section 3, the events table in section 8, decisions D44 to D47. The `containers` server is item 10a ([`containers.md`](containers.md)).

## What it does

```mermaid
flowchart TD
    E1["master_green<br/>(CI passed on master)"] --> P
    E2["approval_decided<br/>(Christopher approved or rejected)"] --> C["check_approval:<br/>asked by this agent? approved?"]
    C -->|no| N["nothing to do"]
    C -->|approved| P["plan_deploy"]
    P -->|"staging runs it, or newer; not on master;<br/>an incident is open (item 13a)"| N
    P -->|"blocked for now: deploy or restart running,<br/>CI or images not ready, frozen,<br/>incidents unreadable"| W["exit 1: the dispatcher<br/>tries again in 1 and 5 min"]
    P -->|"approval needed: first deploy,<br/>risk at the threshold, ..."| A["request_approval<br/>and stop"]
    P -->|routine| M["release check (model):<br/>deploy or ask_human"]
    M -->|ask_human| A
    M -->|deploy, or no answer| D["deploy_application,<br/>follow it to the end"]
    P -->|approved| D
    D -->|reverted or failed| H["log_audit_event: hand-off<br/>to a person"]
```

- **The plan decides.** `plan_deploy` (item 10a) reports blockers and whether Christopher must approve: a first deploy, a commit not on `master`, a risk score at the threshold (a migration, money, auth, CI, policy or Terraform change), unrelated history. The agent only reads it.
- **Asking, then waiting for the decision.** When an approval is needed, the agent asks with `request_approval` and stops. When Christopher approves or rejects in GitHub, the approval run finishes. The webhook (or the poller) turns that into an `approval_decided` event, and the dispatcher starts the agent again with the commit and the request ID. The agent acts only on approvals it asked for itself: approvals the console asked for are Christopher's to use.
- **The release check.** For a routine deploy (no approval needed), the model reads the plan: the commits that would ship (their titles, as untrusted text), the files, the risk factors. It answers `deploy` or `ask_human`, with reasons. It can make the agent ask Christopher; it can't make a blocked or unapproved deploy happen, because the servers refuse those whatever it says. It gets no tools. If it can't answer (no key, budget spent, an error), the servers' rules decide alone, and the deploy goes ahead.
- **Following the deployment.** The deploy runs in the background on the server; the agent checks `get_deployment_status` every 5 seconds, for up to 7 minutes (`LM_OPS_DEPLOY_WAIT_S`). A deploy that failed or reverted itself is handed to a person with `log_audit_event` (kind `handoff`). Incidents arrive with items 12 and 13.
- **Commits stay in order.** A `master_green` event for an older commit than staging runs is "superseded"; the plan refuses to go back (that's a rollback, which only Christopher starts for now).
- **Its Git work (item 14b, [`repo-health.md`](repo-health.md)).** Each commit it deploys successfully gets a release tag (`create_release_tag`, `staging-YYYY.MM.DD.N`); the event log's line ends `; tagged staging-...`. Once a week (`clean_branches`, `--cleanup`) it asks Christopher to approve deleting the merged branches and finished `test/` demos as one list, and deletes exactly that list when he approves (`--cleanup --request-id`).
- **The platform (item 15b, [`platform-agents.md`](platform-agents.md)).** Every hour (`plan_platform`, `--platform`) it asks for an approval of what Terraform would change, once per change, and applies exactly the plan Christopher approved (`--platform --request-id`).

Its writes: `deploy_application`, `request_approval`, `log_audit_event`, since item 14b `create_release_tag` and `delete_branches`, and since item 15b `apply_changes`. They count against the deployer's budget, 20 writes an hour since item 15a, and stop when the freeze switch is on.

### Its events

| Event | Comes from | The agent gets |
|---|---|---|
| `master_green` | a `push` run of `ci.yml` on `master` that passed (webhook or poller) | `--sha <commit>` |
| `approval_decided` | a finished run of `approval.yml` that request_approval started, approved or rejected (webhook or poller) | `--sha <commit> --request-id apr-...` for deploy approvals; `--rollback-to <commit> --request-id apr-...` for rollback approvals (item 13b); `--cleanup` or `--platform` with the request ID for branch cleanups and platform applies (items 14b and 15b); others are skipped |
| `plan_platform` | the dispatcher's timer, every hour (item 15b) | `--platform` |
| `rollback_requested` | the containers server, when the incident agent asks for a rollback during an incident (item 13b) | `--rollback-to <commit> --incident N` |

Approval runs never become `run_failed` events, even when a rejection ends them as failed. The event is only a hint: the agent asks `check_approval`, and the containers server checks the approval with GitHub again before it deploys.

### Rollbacks an incident asks for (item 13b)

On `rollback_requested` the agent plans the rollback (`plan_deploy`, kind `rollback`) and asks Christopher to approve it; on his approval it rolls back (`rollback_application`) and follows it like a deploy. Each step goes to the incident's timeline (`update_incident` on the monitoring server), which wakes the incident agent. It skips a rollback whose incident was resolved before the approval came, and writes `No rollback: …` when one won't happen (rejected, expired, blocked). The whole flow is in [`staging-incidents.md`](staging-incidents.md#rollbacks).

## Set it up (as `lmops`)

```bash
sudo machinectl shell lmops@
```

1. **Update**, then restart the containers server (Ctrl+C in its terminal, then start it again; its plan now lists the commits and files):
   ```bash
   cd ~/loan-manager
   git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
   ```
2. **The agent's key:**
   ```bash
   cd ~/loan-manager
   python3 ops/common/keys.py new --identity deployment-agent-staging \
     --out ~/.config/lm-ops/keys/deployment-agent-staging.key --register ~/.config/lm-ops/identities.json
   ```
3. **Its settings:**
   ```bash
   cat > ~/.config/lm-ops/deployment-agent.env <<'EOF'
   LM_OPS_AGENT_IDENTITY=deployment-agent-staging
   LM_OPS_AGENT_KEY_FILE=~/.config/lm-ops/keys/deployment-agent-staging.key
   LM_OPS_CICD_URL=http://127.0.0.1:18101/mcp
   LM_OPS_CONTAINERS_URL=http://127.0.0.1:18104/mcp
   LM_OPS_MODEL=gpt-6.1-terra
   LM_OPS_REASONING_EFFORT=low
   LM_OPS_OPENAI_KEY_FILE=~/.config/lm-ops/openai.key
   LM_OPS_WEEKLY_CAP_USD=3
   LM_OPS_RUN_CAP_USD=0.50
   EOF
   ```
   Without `LM_OPS_OPENAI_KEY_FILE` it runs on the servers' rules only.
4. **Check it:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.deployment \
     --env-file ~/.config/lm-ops/deployment-agent.env --check --check-model
   ```
   Expected: settings OK; the containers server's tools for this identity (`backup_database`, `check_health`, `deploy_application`, `get_deployment_status`, `get_service_status`, `plan_deploy`, `rollback_application`); the budget used so far; `Model gpt-6.1-terra: OK`; `Server http://127.0.0.1:18101/mcp: OK (approvals and audit notes).`
5. **Turn it on for events:** add this line to `~/.config/lm-ops/events.env`:
   ```bash
   echo 'LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV=~/.config/lm-ops/deployment-agent.env' >> ~/.config/lm-ops/events.env
   ```
   Then restart the dispatcher (Ctrl+C, start again). To turn the agent off, remove the line: `master_green` events are then logged and skipped.

## Run it by hand

```bash
D="$HOME/.local/share/lm-ops/venv/bin/python -m ops.agents.deployment --env-file $HOME/.config/lm-ops/deployment-agent.env"
$D --master --dry-run     # what it would do with master's newest green commit
$D --master               # do it
$D --sha <commit>         # one commit
$D --rollback-to <commit> --incident N --dry-run   # what it would do with a rollback request
```

Exit codes: 0 handled (deployed, asked, or nothing to do); 1 blocked for now or an error (the dispatcher retries); 2 settings or a server it couldn't reach.

## Demo (screenshot 2 for item 10b): master goes green, the agent deploys it

With the dispatcher running and the agent turned on (steps 1 to 5), merging a pull request is the demo. CI passes on `master`, the poller (or the webhook) queues `master_green`, and the dispatcher starts the agent, which plans, runs the release check and deploys.

1. In the dispatcher's terminal, watch for the line `#N master_green master:<sha> -> deployment-agent: done (deployed <sha12>: deployment #M succeeded)`.
2. The event log, as `lmops`:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events log
   ```
3. The deployment, in your terminal (with `PY`, `KEY` and `STAGING` from [`containers.md`](containers.md), step 6):
   ```bash
   $PY -m ops.console.call $STAGING call get_deployment_status '{"limit": 1}'
   ```
   `requested_by` is `deployment-agent-staging`.

Those lines and the deployment are the screenshot. A change that needs an approval shows the other path: the dispatcher's line says `asked for apr-...`, GitHub waits for your review, and after you approve, an `approval_decided` event starts the agent again and it deploys.

## How this maps to the lessons

| Lesson topic | Here |
|---|---|
| Building on high-level tools | The agent's whole job is three tools of the containers server: plan, deploy, follow; the server owns every step and check |
| AI-first with human oversight | Routine deploys need no click; anything unusual waits for Christopher in GitHub |
| AI judgment, bounded | The model's release check can only add caution: it has no tools, its text can't skip a server rule, and without it the rules decide |
| Event-driven coordination | `master_green` starts it; the approval's completion (`approval_decided`) starts it again; blockers that clear by themselves are retried by the dispatcher |
| Audit trail | The agent's calls carry the event's correlation ID through both servers; a hand-off or a model's request for an approval is noted in the audit log |

## Limits

- It rolls back only when an incident asks (item 13b), and only with Christopher's approval. A deploy that fails its health gate reverts itself (item 10a); any other rollback is Christopher's (`rollback_application` with an approval, from the console).
- It deploys only `master` commits. A branch can go to staging only by Christopher's hand (CI with `publish_images`, then the console).
- Approvals aren't re-sent: a request that expires after 24 hours stays expired until the next `master_green` asks again.
- A hand-off goes to the audit log for now; notifications (ntfy) and incidents arrive with items 12 and 13.
