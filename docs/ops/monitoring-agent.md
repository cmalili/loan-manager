# The monitoring agent: what needs Christopher, and only that (item 12b)

`monitoring-agent-staging` runs every 5 minutes. It reads the alerts, the approvals waiting for Christopher and the servers' audit logs, decides what deserves his attention, and sends it to his phone through the monitoring server (item 12a, [`monitoring-server.md`](monitoring-server.md)). A critical alert gets an urgent push and an incident; a high one gets a push; medium ones wait for the morning digest; low ones stay on the dashboards. An outside service, Healthchecks.io, hears from the dispatcher after every run, so a monitor that fails or stops (the laptop asleep, the dispatcher down) is reported too.

Lessons: Pipeline Monitoring and Alerting Integration (notification routing by severity, alert fatigue, escalation), and the event-driven agents of the earlier items. Design: sections 3, 4.4 and 8, decisions D61 to D65.

## How it fits

```mermaid
flowchart LR
    D["dispatcher<br/>timer every 5 min"] -->|"monitor_staging"| MA["monitoring-agent-staging"]
    D -->|"each run's exit status<br/>(ping URL: a secret)"| HC["Healthchecks.io"] -->|"down or paused"| E["Christopher's email"]
    MA -->|"alerts, record, security alerts;<br/>pushes, incidents"| MO["monitoring server<br/>127.0.0.1:18103"]
    MA -->|"list_approvals"| CI["cicd server<br/>127.0.0.1:18101"]
    MA -.->|"new alerts only:<br/>group and word"| M["model"]
    MO --> P["Prometheus"]
    MO --> N["ntfy"] --> PH["Christopher's phone"]
    MO --> INC["loan-manager-incidents"]
    MO -->|"audit logs"| AL[("~/.local/state/lm-ops/audit")]
```

## What each run does

| What happened | When it's sent | What Christopher gets |
|---|---|---|
| A critical alert started firing | The first run after it fires | An urgent push (priority 5) and an incident, or the push joins the open incident that covers it; tapping the push opens the incident |
| A high alert started firing | The first run after it fires | A push (priority 4); an incident only if the model judges the impact serious and lasting |
| Medium alerts firing | The daily digest | One line in the digest |
| The repository's health (item 14b, [guide](repo-health.md)) | The daily digest | One line from the git server's `get_repo_health`: open and flagged pull requests, branches that can go, quiet branches with unmerged work by name, the newest release |
| A GitHub rule or the platform changed by hand (item 15b, [guide](platform-agents.md)) | Every hour, its own run (`--drift`) | A security push for what only you can fix, once, and one when it's undone. One line in the daily digest |
| Low alerts | Never pushed | The Grafana dashboards |
| Every alert of a push has stopped | The first run after | A `Resolved:` push (at most priority 3), and a status entry on the incident: "Cleared by 08:41 UTC". The incident stays open; resolving it is the incident agent's job (item 13b, [guide](staging-incidents.md)) or Christopher's |
| An agent asked for an approval | The first run after the request | `Approval needed: Deploy of commit abc1234 waits for you` (priority 4); tapping it opens the approval run in GitHub. One reminder if it still waits after 4 hours. His own console's requests get none: he made them |
| A security alert in an audit log (5 refusals, rejected keys or calls over the limit by one identity within 5 minutes, items 4 and 16b) | The first run after | `Security: Rejected keys: unknown on monitoring` (priority 4), with where to look |
| One of the five servers hasn't worked for 10 minutes (item 16a, [guide](resilience.md)) | The first run after | `The containers server isn't working` (priority 4), once per outage, and a `Resolved:` push when it works again. Not for the monitoring server itself: then the run fails, and Healthchecks.io emails |
| Once a day | The first run after 8:00 (local time) | `Digest: lm-ops on Mon Dec 21` (priority 3): medium and low alerts firing, open incidents, approvals waiting, what was sent in the last day, delivery numbers |
| A critical alert was pushed while GitHub failed | A later run, while it still fires | The incident opens then, without a second push. Not if one was already opened for that outage, so an incident Christopher closes by hand stays closed |
| The run itself failed, or runs stopped | At once (failed) or after 15 minutes (stopped) | Healthchecks.io's email: the check is down, with the run's summary |

Alerts that fire for under 2 minutes never reach the agent: the rules' `for` holds them as pending (item 11a). A push arrives up to 5 minutes after an alert fires, at the next run.

## How it remembers (keys)

The agent keeps no state of its own. What it has sent is the monitoring server's record (`get_notifications`, the `notifications` table, D62), and each push's key names what it covers:

| Key | Covers |
|---|---|
| `alert:StagingBackendDown@1766386154:StagingNotReady@1766386160` | One push for these alerts, each named with the time it started firing (one outage of each) |
| `resolved:<the same>` | The push saying they cleared |
| `approval:apr-46a127ae504d`, `approval:apr-46a127ae504d:reminder` | The approval push and its reminder |
| `security:monitoring:2026-12-22T07:03:16.190Z` | One security alert line |
| `server-down:containers@1767229200`, `server-back:containers@1767229200` | One outage of a server, named with the time it began, and its end |
| `digest:2026-12-21` | That day's digest |

Each run reads the last 7 days of the record. An alert whose start time is in a key has been told; if it stops and fires again, its new start time makes a new key and a new push. The server de-dupes too: the agent asks it to send each of these keys at most once a week (the digest's once in two days), and the monitor's budget of 30 writes an hour caps everything else (D58, item 7).

## The model's part

The model is called only when new critical or high alerts start firing, which is rare; quiet runs cost nothing. It gets the new alerts as data (labels and annotations come from the watched systems) and answers once, with groups of related alerts, a lock-screen title and a short summary for each, and whether a high group deserves an incident (D63). It has no tools and can't send anything. The agent checks its answer: unknown alert names are dropped, an alert in two groups stays in the first, a critical group always opens an incident whatever the model says, and alerts the model left out are grouped by the rules. Without a model (no key, `--no-ai`, the budget reached, or an error) the rules group by rule group and word the push from the alerts' own summaries.

## The heartbeat

After each `monitor_staging` run, the dispatcher posts the run's exit status to the Healthchecks.io check, with the run's summary as the ping's body (D64): `0` is up; `1` (the run couldn't do its job, such as Prometheus down or a push refused) and `2` (it couldn't start) mark the check down at once. No ping within 15 minutes (5-minute period, 10 minutes' grace) also marks it down: the laptop asleep, the dispatcher stopped. Healthchecks emails Christopher when the check goes down and again when it's back.

The ping URL lives in a file only the dispatcher reads (`LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE`), never in the agent's settings: the agent can't report itself healthy, because the dispatcher reports what the run actually did. The URL is a secret (anyone with it could fake pings) and never appears in a log.

While the freeze switch is on, agent writes are refused, pushes included, so the dispatcher queues no monitoring runs and pings `1` with `paused: the freeze switch is on, so nothing is sent` instead (D65). The check goes down with that reason, and comes back with the first run after the freeze.

## Set it up (as `lmops`)

You need item 12a's setup (the monitoring server running, ntfy on your phone) and the cicd server and dispatcher from earlier items.

```bash
sudo machinectl shell lmops@
```

1. **Update**, then restart the cicd and monitoring servers (each: Ctrl+C in its terminal, then start it again). The cicd server lists approvals for the agent (`list_approvals`); the monitoring server has the record and the security alerts:
   ```bash
   cd ~/loan-manager && git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.monitoring --env-file ~/.config/lm-ops/monitoring.env
   ```
2. **The agent's key** was made in item 12a (step 6): `ls ~/.config/lm-ops/keys/monitoring-agent-staging.key`. If it's missing:
   ```bash
   cd ~/loan-manager
   python3 ops/common/keys.py new --identity monitoring-agent-staging \
     --out ~/.config/lm-ops/keys/monitoring-agent-staging.key --register ~/.config/lm-ops/identities.json
   ```
3. **Its settings:**
   ```bash
   cat > ~/.config/lm-ops/monitoring-agent.env <<'EOF'
   LM_OPS_AGENT_IDENTITY=monitoring-agent-staging
   LM_OPS_AGENT_KEY_FILE=~/.config/lm-ops/keys/monitoring-agent-staging.key
   LM_OPS_MONITORING_URL=http://127.0.0.1:18103/mcp
   LM_OPS_CICD_URL=http://127.0.0.1:18101/mcp
   LM_OPS_MODEL=gpt-6.1-terra
   LM_OPS_REASONING_EFFORT=low
   LM_OPS_OPENAI_KEY_FILE=~/.config/lm-ops/openai.key
   LM_OPS_WEEKLY_CAP_USD=3
   LM_OPS_RUN_CAP_USD=0.50
   LM_OPS_MONITOR_DIGEST_HOUR=8
   LM_OPS_MONITOR_REMIND_AFTER_H=4
   EOF
   ```
   Without `LM_OPS_OPENAI_KEY_FILE` it runs on the rules only.
4. **Check it:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.monitoring \
     --env-file ~/.config/lm-ops/monitoring-agent.env --check --check-model
   ```
   Expected: `Settings: OK`; the monitoring server's tools for this identity (`check_alert_status`, `create_incident`, `get_delivery_metrics`, `get_incidents`, `get_notifications`, `get_security_alerts`, `query_pipeline_metrics`, `send_alert`, `update_incident`); the budget; `Model gpt-6.1-terra: OK`; `Server http://127.0.0.1:18101/mcp: OK (approvals).`; `Digest: daily at the first run after 8:00 (PST); approval reminders after 4 h.`
5. **A dry run**, which decides but sends nothing:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.monitoring \
     --env-file ~/.config/lm-ops/monitoring-agent.env --dry-run
   ```
   With nothing firing: `Summary: nothing new (nothing firing)`, or `would: digest (...)` after 8:00.
6. **The Healthchecks.io check** (browser):
   1. Open https://healthchecks.io/ and click **Sign Up** (top right). Enter your email, click **Email Me a Link**, and open the link it emails you: it signs you in, with no password. The free plan (20 checks) is enough.
   2. In the project it opens: **Add Check**. Name the check `lm-ops monitoring` and set its schedule to **Simple**, **Period** 5 minutes, **Grace Time** 10 minutes. If the check appears without asking, open it and change its name and schedule there.
   3. Copy the check's ping URL from its page (`https://hc-ping.com/` and a long ID). Don't paste it into a chat or a note: anyone with it can fake pings.
   4. Email notifications to your address are on by default. Leave them.

   Back in the `lmops` shell, save the URL without showing it (paste it at the prompt, then Enter):
   ```bash
   (umask 077; read -rsp "Ping URL: " URL; echo; printf '%s\n' "$URL" > ~/.config/lm-ops/healthchecks.url; unset URL)
   ```
7. **Turn it on for events:** add two lines to `~/.config/lm-ops/events.env`, then restart the dispatcher (Ctrl+C in its shell, then its usual command):
   ```bash
   echo 'LM_OPS_EVENTS_MONITORING_AGENT_ENV=~/.config/lm-ops/monitoring-agent.env' >> ~/.config/lm-ops/events.env
   echo 'LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE=~/.config/lm-ops/healthchecks.url' >> ~/.config/lm-ops/events.env
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```
   Within 5 minutes the dispatcher's terminal shows `#N monitor_staging timer:monitor_staging:... -> monitoring-agent: done (nothing new (nothing firing))`, and the check on healthchecks.io turns green, with that summary as the last ping's body. To turn the agent off, remove the first line (and the second, or Healthchecks reports it down).

## Run it by hand

```bash
M="$HOME/.local/share/lm-ops/venv/bin/python -m ops.agents.monitoring --env-file $HOME/.config/lm-ops/monitoring-agent.env"
$M --dry-run     # what it would send now
$M               # one run, as the dispatcher does
$M --no-ai       # the rules only
$M --json        # the report as JSON (the dispatcher reads its summary)
```

Exit codes: 0 the run did its job; 1 something failed (Prometheus or a server unreachable, a push or an incident refused); 2 the settings, or the monitoring server unreachable. A run by hand doesn't ping Healthchecks.

## Demo (screenshot 2 for item 12b)

As `lmops`, with the servers, the dispatcher and the agent running (steps 1 to 7), and the dispatcher's terminal in view: each run prints one line there. A step waits for the next run, at the next 5-minute mark (:00, :05, :10, ...). Set these once:

```bash
PY=~/.local/share/lm-ops/venv/bin/python
INC="--url http://127.0.0.1:18103/mcp --key-file $HOME/.config/lm-ops/keys/incident-agent-staging.key"
```

1. **An outage:** take staging's backend down:
   ```bash
   docker stop lmops-staging-backend
   ```
   About 2 minutes later `StagingBackendDown` and `StagingNotReady` fire. Nothing to type: the next run sends one urgent push for both (`Critical: ...`, worded by the model) and opens an incident; tapping the push opens it. The dispatcher's line ends like `-> monitoring-agent: done (opened incident #3; 1 alert push(es) (2 firing; 1 sent))`, with the incident's number.
2. **No repeats:** the runs after it print `nothing new (2 firing)`, and nothing reaches the phone. After 5 minutes the medium `MonitoringTargetDown` (the backend's scrape target) joins: `nothing new (3 firing)`, still no push; it waits for the digest. `$PY -m ops.events log` hides these quiet runs (`--all` shows them).
3. **Recovery:**
   ```bash
   docker start lmops-staging-backend
   ```
   The next run after the alerts clear sends `Resolved: ...`, and the incident's timeline gets "Cleared by ...". After that push, resolve the incident, as the incident agent will from item 13 (`get_delivery_metrics` then counts its time to restore). Its number is in step 1's dispatcher line, or:
   ```bash
   $PY -m ops.console.call $INC call get_incidents '{"state": "open"}'
   ```
   Then, with that number:
   ```bash
   N=3   # the open incident's number
   $PY -m ops.console.call $INC call resolve_incident "{\"number\": $N, \"summary\": \"The backend container was stopped for the item 12b demo and started again; /ready passes.\", \"reason\": \"alerts cleared\"}"
   ```
   `"state": "resolved"`. If it says `CONFLICT` (`active`), an alert hasn't cleared yet: wait a minute and run it again. `NOT_FOUND` means that number isn't one of the monitoring server's incidents: check the list.
4. **An approval waiting:** ask for one by hand as the deployment agent (the agent that asks for deploy approvals), for `master`'s commit:
   ```bash
   SHA=$(git -C ~/loan-manager rev-parse origin/master)
   $PY -m ops.console.call --url http://127.0.0.1:18101/mcp --key-file ~/.config/lm-ops/keys/deployment-agent-staging.key call request_approval "{\"action\": \"deploy\", \"target\": \"commit:$SHA\", \"reason\": \"item 12b demo: an approval push\"}"
   ```
   The next run sends `Approval needed: Deploy of commit ... waits for you`; tapping it opens the approval run. Then **reject** it there (**Review deployments** > Reject): the deployment agent sees the rejection and deploys nothing.
5. **A security alert:** six calls with a random key the server doesn't know:
   ```bash
   WRONG="lmops_$(python3 -c 'import secrets; print(secrets.token_hex(20))')"
   for i in 1 2 3 4 5 6; do curl -s -o /dev/null -w "%{http_code} " -X POST http://127.0.0.1:18103/mcp \
     -H "Authorization: Bearer $WRONG" \
     -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
     -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'; done; echo
   ```
   `401` six times; the next run sends `Security: Rejected keys: unknown on monitoring`.
6. **The heartbeat:** turn the freeze on, wait past the next 5-minute mark, then turn it off:
   ```bash
   $PY -m ops.events --env-file ~/.config/lm-ops/events.env freeze on --reason "item 12b demo: heartbeat"
   ```
   At the mark the dispatcher queues no run and pings Healthchecks with a failure: the check turns red with `paused: the freeze switch is on, so nothing is sent`, and Healthchecks emails you. Then:
   ```bash
   $PY -m ops.events --env-file ~/.config/lm-ops/events.env freeze off
   ```
   The next run turns the check green again (and Healthchecks emails that it's back).
7. **Screenshot 2, one image:** your phone's notification list (the pushes from steps 1, 3, 4 and 5) beside the check's page on healthchecks.io, whose event log shows each run, the paused failure included (click an event to see the run's summary).

## Day to day

- **Where things stand:** the dispatcher's terminal; `python -m ops.events log` (quiet runs hidden); healthchecks.io (one line per run).
- **Too many pushes:** a rule firing too easily is fixed in its rule (`infra/monitoring/prometheus/rules`, with a test), not by muting the agent. The monitor may write 30 times an hour (item 7), so a storm can't flood the phone.
- **The digest's hour** is `LM_OPS_MONITOR_DIGEST_HOUR` in `monitoring-agent.env`, in the laptop's time zone.
- **If the ping URL leaks:** delete the check on healthchecks.io and add a new one (step 6), save its URL, and restart the dispatcher.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check`: `MISSING tools on http://127.0.0.1:18101/mcp: list_approvals` | The cicd server runs older code: restart it after `git pull` (step 1) |
| `--check`: tools `get_notifications` or `get_security_alerts` missing | The same for the monitoring server |
| The dispatcher skips `monitor_staging`: `LM_OPS_EVENTS_MONITORING_AGENT_ENV not set` | Step 7, then restart the dispatcher |
| The dispatcher won't start: `LM_OPS_EVENTS_HEALTHCHECKS_URL_FILE ... readable by other users` | `chmod 600 ~/.config/lm-ops/healthchecks.url` |
| `... should hold the check's ping URL` | The file must hold only the URL, `https://hc-ping.com/...`; save it again (step 6) |
| Healthchecks shows the check down with `error: check_alert_status: ...` | Prometheus isn't answering (`docker ps --filter name=lmops-prometheus`) |
| `error: list_approvals: SERVER_DOWN` or `SERVER_UNAVAILABLE` | The cicd server isn't running; alerts still go out, approvals wait until it's back |
| Down with `paused: the freeze switch is on` | Expected while frozen: `python -m ops.events freeze off` |
| A push you expected didn't come | `$M --dry-run` says what the agent sees; `get_notifications` (console) says what was sent. Pending alerts, medium ones and your own approval requests aren't pushed |

## How this maps to the lesson

| Lesson topic | Here |
|---|---|
| Notification routing by severity | Critical: urgent push and incident; high: push; medium: digest; low: dashboard |
| Alert fatigue | One push per group of related alerts and per outage, a resolved push only when all of them clear, nothing for pending alerts, a daily digest for the rest; the server enforces the keys and a 30-an-hour budget |
| Escalation | Approvals reach the phone, with one reminder after 4 hours, and expire after 24 (item 8) |
| Monitoring the monitor | An external heartbeat from the dispatcher, failing on errors, pauses and silence |
| AI in alert handling | The model groups and words; the rules decide what's critical and what opens an incident; the servers check everything |
| Event-driven agents | A dispatcher timer starts it; `incident_opened` hands an incident to the incident agent (item 13b) |

## Limits

- **It runs while the laptop and the dispatcher run.** Healthchecks says when they don't; systemd services arrive in item 17.
- **Five-minute steps:** a push comes up to 5 minutes after an alert fires.
- **The record covers 7 days** and the newest 200 notifications. In a long storm, an older push can drop out; the server's once-a-week keys still stop it repeating.
- **The digest shows what's firing at that moment;** a medium alert that fired and cleared in the night isn't in it (the dashboards keep its history).
- **One person:** no escalation beyond Christopher, and one reminder per approval.
- **Not yet:** the daily drift check and the weekly repository-health check in design section 3 come with the items that build them (15 for drift).
