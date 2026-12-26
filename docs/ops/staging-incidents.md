# Staging incidents: the incident agent's second job (item 13b)

When the monitoring server opens an incident, `incident-agent-staging` works it on its own. It reads the runbook, looks at staging, and does one of four things: restart an app service, ask for a rollback, wait for the alerts to clear, or hand the incident to Christopher with a push. Once Prometheus reports none of the incident's alerts, it resolves the incident with a five-part summary. The deployment agent handles the rollbacks it asks for, and only after Christopher approves.

The incident-only tools it uses are item 13a ([`incident-powers.md`](incident-powers.md)). Item 5's job, pipeline failures, is [`incident-agent.md`](incident-agent.md). Lessons: Security and Access Control in MCP (an agent using powers that only an incident unlocks, with limits the servers enforce), Pipeline Monitoring and Alerting Integration (from an alert to a resolved incident), and Approval Workflows and Human-AI Collaboration (rollbacks behind an approval, handing over). Design: [`design.md`](design.md), sections 3, 5.3 and 8, decisions D72 to D77.

## How it fits

```mermaid
flowchart TD
    MA["monitoring agent<br/>(every 5 minutes)"] -->|"create_incident"| MO["monitoring server"]
    MO -->|"incident_opened"| Q[("event queue")]
    Q --> IA["incident-agent-staging<br/>--incident N"]
    IA -->|"get_incidents, check_alert_status,<br/>update_incident, resolve_incident"| MO
    IA -->|"runbook prompt, status, health, logs,<br/>restart_service, request_rollback"| CO["containers server"]
    CO -->|"rollback_requested"| Q
    Q --> DA["deployment-agent-staging<br/>--rollback-to SHA"]
    DA -->|"request_approval"| CI["cicd server"] -->|"push"| C(["Christopher approves"])
    C -->|"approval_decided"| Q
    DA -->|"rollback_application"| CO
    DA -->|"timeline entries"| MO
    MO -->|"incident_updated<br/>(entries by anyone but the incident agent)"| Q
```

## What a run does

The dispatcher starts the agent on `incident_opened` and `incident_updated` (`--incident N`). Each run reads the incident with its timeline, Prometheus's alerts, and staging's deployments, then decides afresh. It keeps no state of its own: what it did is in the timeline (its own entries, signed with its identity) and in the deployments that carry the incident's number (D72).

1. **The incident is resolved:** nothing to do.
2. **None of its alerts is firing or pending:** it resolves the incident with a summary (below).
3. **It already handed the incident to Christopher:** nothing more. From then on the incident is his, and the agent only resolves it once the alerts clear (D75).
4. **A deploy, rollback or restart is running:** it waits. The run exits 1, so the dispatcher tries again after 1 and 5 minutes.
5. **It asked for a rollback:** it waits for that rollback. Once the rollback ran: if staging is healthy, it waits for the alerts to clear; if staging still fails, or the rollback won't happen, it hands over.
6. **Otherwise it works the runbook** for the incident's alerts: `database-down` when the database container isn't running or healthy, `high-error-rate` for error-rate and latency alerts, otherwise `staging-down`. The rules gather the facts and list the actions allowed now, and one action is chosen (next section). After a restart, the agent follows it and checks health. If staging still fails, it decides once more, and that is all for one run (D74). When staging is back, it waits up to `LM_OPS_INCIDENT_CLEAR_WAIT_S` (90 s) for Prometheus to clear the alerts, then resolves. If the alerts take longer, the monitoring agent's "Cleared by …" entry starts the agent again.

## The actions, the rules and the model

| Action | Allowed when | What the servers check again |
|---|---|---|
| Restart `backend` or `frontend` | The container exists, the database is up, and fewer than 2 restarts of that service were made in this incident | The incident is open and was opened by the monitoring server; at most 2 per service per incident; no deploy running (D66 to D68) |
| Ask for a rollback | The database is up, and an earlier commit deployed successfully | The incident is open; the server picks the last good commit; Christopher approves (D70) |
| Watch | Staging passes its health checks | Nothing: no action |
| Hand over | Always | The escalation entry sends Christopher a push |

**Without a model** (no key, or `--no-ai`), the rules decide: a database that's down goes straight to Christopher (no tool may touch it). A stopped or unhealthy app container that hasn't been restarted in this incident gets one restart. A staging that answers again is watched. Anything else is handed over.

**With a model** (`gpt-6.1-terra`, low effort), the model gets the runbook (the containers server's `runbook-<name>` prompt), the timeline, the facts and the allowed actions. It may read logs, status, health, deployments, alerts and metrics (read-only tools on both servers, through one session group), and answers with `report_incident_plan`: a diagnosis, up to three evidence lines, one action from the allowed list, the reason, a hand-over note, and any text aimed at an agent that it found. The agent acts on that answer:

- An action outside the allowed list is ignored, and the rules decide instead.
- **Any text aimed at an agent** (in logs, alerts or the timeline) turns the choice into a hand-over, with the text quoted for Christopher.
- When only a hand-over is allowed (the database is down), the model isn't asked.

The agent writes one timeline entry per action: `Restarted backend (restart #12; 1 more allowed in this incident): back and ready …`, `Asked for a rollback from … to … (event #…)`, or `Over to you, Christopher: …` with what it found, what staging looks like, what was done so far, and what to try. The model's diagnosis appears as `Found: … (model, medium confidence)`.

**Spending:** each model call is paid for in advance against the weekly cap ($3) and the job's cap ($0.50), shared by both decisions and the summary of one run. A run that restarts and resolves makes two or three calls.

## The summary

The agent resolves an incident with five parts, as the runbooks ask (D76):

1. **What failed:** the alerts, when the incident opened, when Prometheus reported them clear.
2. **Cause:** as far as the evidence goes.
3. **What was done:** the restarts and rollbacks with the incident's number, hand-overs, and Christopher's comments.
4. **Time to restore:** from the incident's opening to the alerts clearing.
5. **Follow-ups.**

The agent computes parts 1 and 4 from the record. The model writes parts 2, 3 and 5 from the timeline and the deployments. Without a model, or if the model finds text aimed at an agent in the record, the rules write them: the agent's own diagnosis, the actions with their times, and follow-ups such as "find out why backend stopped" or "fix the commit that was rolled back". The last line says who wrote what. The monitoring server checks Prometheus again before it closes the incident.

## Rollbacks

The incident agent only asks. The deployment agent rolls back, and only after Christopher approves (D70, D77):

1. The incident agent calls `request_rollback`. The containers server picks the target, the newest commit that deployed successfully other than the current one, and queues `rollback_requested`.
2. The dispatcher starts the deployment agent with `--rollback-to SHA --incident N`. It plans the rollback (`plan_deploy`, kind `rollback`), asks for Christopher's approval (`request_approval`, action `rollback`), and writes `Asked Christopher to approve the rollback … (apr-…): <link>` to the incident. The monitoring agent's next run pushes the approval to Christopher's phone.
3. Christopher approves the approval run in GitHub. Its end becomes `approval_decided`, and the dispatcher starts the deployment agent with `--rollback-to SHA --request-id apr-…`. The agent checks the approval, rolls back (`rollback_application`), follows it to the end, and writes the outcome to the incident: `Rollback #N from … to … succeeded. Staging runs …`, or reverted or failed with the error.
4. That entry wakes the incident agent (D71). Staging healthy: it watches and resolves. Otherwise it hands over.

The containers server links a rollback to the incident that asked for it from its own record: its `rollback_requested` event for that commit, within the approval window (24 hours). `plan_deploy` shows the link (`incident`, and "asked for by incident #N" in the summary), and the rollback's deployment record keeps it. If the incident was resolved before the approval came, the deployment agent rolls nothing back. When a rollback won't happen (Christopher rejected it, the approval expired, the plan is blocked), the deployment agent writes `No rollback: …` to the incident, and the incident agent hands over.

The deployment agent gets two grants on the monitoring server for this: `get_incidents` and `update_incident`.

## Settings

Nothing new is required. The agents use their existing env files (`~/.config/lm-ops/incident-agent.env`, `~/.config/lm-ops/deployment-agent.env`), and the servers' URLs default to the laptop's ports. One optional setting for the incident agent:

| Setting | Default | What |
|---|---|---|
| `LM_OPS_INCIDENT_CLEAR_WAIT_S` | 90 | Once staging is back, how long the agent waits for Prometheus to clear the alerts before it leaves the incident to the monitoring agent's "Cleared" entry (0 to 600; 0: don't wait). The dispatcher gives a run 600 s |

## Set it up (as `lmops`)

Open a shell as `lmops` (`sudo machinectl shell lmops@`), then `cd ~/loan-manager`.

1. **Update the code** after the pull request is merged:
   ```bash
   git pull --ff-only
   ```
   No new dependencies and no new schema. The servers reload `ops/policy.yaml` by themselves, which gives the deployment agent its two monitoring grants.
2. **Turn on the incident agent for events,** if item 7's setup didn't:
   ```bash
   grep -q INCIDENT_AGENT_ENV ~/.config/lm-ops/events.env || echo 'LM_OPS_EVENTS_INCIDENT_AGENT_ENV=~/.config/lm-ops/incident-agent.env' >> ~/.config/lm-ops/events.env
   ```
3. **Check both agents:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.incident --env-file ~/.config/lm-ops/incident-agent.env --check
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.deployment --env-file ~/.config/lm-ops/deployment-agent.env --check
   ```
   The first should end with `Server http://127.0.0.1:18104/mcp: OK (staging incidents).` and the same for `18103`. The second should end with `Server http://127.0.0.1:18103/mcp: OK (incident timelines, for rollbacks).`
4. **Restart two things** (each: Ctrl+C in its terminal, then start it again). The containers server links rollbacks to incidents, and the dispatcher learns the new handlers:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```
   If a start fails with `address already in use`, an old copy is still running: `pgrep -af "ops\.servers\.containers"` finds it, and `pkill -f "ops\.servers\.containers --env-file"` stops it.

## Run it by hand

```bash
PY=~/.local/share/lm-ops/venv/bin/python
$PY -m ops.agents.incident --env-file ~/.config/lm-ops/incident-agent.env --incident 4 --dry-run
$PY -m ops.agents.deployment --env-file ~/.config/lm-ops/deployment-agent.env --rollback-to SHA --incident 4 --dry-run
```

`--dry-run` decides and writes nothing (the model is still asked); `--no-ai` uses the rules only; `--json` prints the whole report.

## Demo (screenshot 2 for item 13b)

As `lmops`, with the four servers, the dispatcher and the monitoring agent running (the dispatcher's terminal shows each run).

1. **Break staging:**
   ```bash
   docker stop lmops-staging-backend
   ```
2. **Wait.** Within about 7 minutes the alerts fire (2 minutes), the monitoring agent sends the urgent push and opens an incident, and the dispatcher starts the incident agent at once. Its line in the dispatcher's terminal reads like `incident #5: restarted backend (#13); resolved: Resolved incident #5 after 4 min.` The whole run takes one to three minutes, most of it waiting for Prometheus.
3. **Check staging:**
   ```bash
   docker ps --filter name=lmops-staging-backend --format '{{.Status}}'
   ```
   Expected: `Up … (healthy)`.
4. **Open the incident in GitHub:** github.com/cmalili/loan-manager-incidents/issues, then the newest closed issue. The timeline shows the monitoring agent's opening, the incident agent's `Restarted backend …: back and ready` entry, and the resolution with the five parts. The issue is closed.
5. **Screenshot 2, one image:** the incident's page from the restart entry down to the resolution. Zoom the browser out (Ctrl and −) until both fit.

If the incident agent's line says `watching: …` instead of `resolved`, Prometheus took longer than 90 seconds. The monitoring agent's next run adds "Cleared by …", which starts the agent again, and it resolves then.

**Optional, a hand-over:** `docker stop lmops-staging-db`. The incident agent sees the database down and hands over at once: your phone gets `Incident #N needs you`. Start it again with `docker start lmops-staging-db`. After the alert clears, the agent resolves the incident and lists the hand-over under what was done.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| The dispatcher logs `handler incident-agent is off` | Setup step 2, then restart the dispatcher |
| The dispatcher logs `nothing handles incident_opened yet` | The dispatcher runs old code: restart it (setup step 4) |
| `waiting: restart #N of backend is still running` | Retried after 1 and 5 minutes; a restart takes up to about 3.5 minutes when the backend doesn't get ready |
| `nothing to do: waiting for the rollback to …` | Approve or reject the rollback's approval run in GitHub; the link is in the incident's timeline |
| `escalated: … refused to restart backend: … the most one incident allows (2)` | Two restarts didn't help: follow the runbook's steps for Christopher |
| The deployment agent says `MISSING tools on http://127.0.0.1:18103/mcp` | The monitoring server hasn't reloaded the policy: `git pull` again, or restart it |
| A rollback for an incident isn't linked (`plan_deploy` shows no `incident`) | The request is older than 24 hours, or the containers server runs old code: restart it |

## How this maps to the lessons

| Lesson point | Where |
|---|---|
| Least privilege, contextual access | The incident agent's restarts and rollback requests work only during an open incident the monitoring server opened (13a), and the agent offers the model only the actions allowed now |
| Human-AI collaboration | Rollbacks wait for Christopher's approval; the agent hands over when unsure, after two actions that didn't help, or when the database is down |
| Prompt-injection defence | Logs and timeline text reach the model as data; text aimed at an agent turns any choice into a hand-over |
| Incident response | Runbook-driven diagnosis, bounded remediation, a timeline of every step, and a post-incident summary |
| MCP prompts | The runbooks reach the agent as the containers server's prompts, read from `master` |

## Limits

- **One action, then at most one more per run.** A run that restarted twice without success hands over; it never loops.
- **Restarts and rollbacks only.** Nothing restarts the database, scales, or changes configuration: those are Christopher's, through Terraform (items 9 and 15).
- **A failed rollback that isn't linked** to its incident (the request was older than 24 hours) leaves the incident agent waiting. The incident stays open until Christopher acts.
- **Time to restore starts at the incident's opening,** not at the first alert, which fired a few minutes earlier.
- **One handler at a time.** A run that waits for Prometheus holds the dispatcher for up to `LM_OPS_INCIDENT_CLEAR_WAIT_S`; incidents come first anyway.
