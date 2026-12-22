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
| Low alerts | Never pushed | The Grafana dashboards |
| Every alert of a push has stopped | The first run after | A `Resolved:` push (at most priority 3), and a status entry on the incident: "Cleared by 08:41 UTC". The incident stays open; resolving it is the incident agent's job (item 13) or Christopher's |
| An agent asked for an approval | The first run after the request | `Approval needed: Deploy of commit abc1234 waits for you` (priority 4); tapping it opens the approval run in GitHub. One reminder if it still waits after 4 hours. His own console's requests get none: he made them |
| A security alert in an audit log (5 refusals or rejected keys by one identity within 5 minutes, item 4) | The first run after | `Security: Rejected keys: unknown on monitoring` (priority 4), with where to look |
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
   1. Open https://healthchecks.io/accounts/signup/ and sign up with your email (the free plan is enough).
   2. In the default project: **Add Check**. **Name:** `lm-ops monitoring`. **Schedule:** Simple, **Period** 5 minutes, **Grace Time** 10 minutes. **Save**.
   3. Copy the check's ping URL (`https://hc-ping.com/` and a long ID). Don't paste it into a chat or a note: anyone with it can fake pings.
   4. **Integrations:** email to your address is on by default. Leave it.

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

## Demo (screenshots for item 12b)

As `lmops`, with the servers, the dispatcher and the agent running (steps 1 to 7). Each step waits for the next run, up to 5 minutes; `$M` (above) runs one at once.

1. **An outage:** take staging's backend down:
   ```bash
   docker stop lmops-staging-backend
   ```
   About 2 minutes later `StagingBackendDown` and `StagingNotReady` fire, and the next run sends one urgent push for both, `Critical: Staging's backend is down` or similar (the model's wording), and opens the incident. The dispatcher's line: `-> monitoring-agent: done (opened incident #2; 1 alert push(es) (2 firing; 1 sent))`.
2. **No repeats:** the runs after it say `nothing new (2 firing)`. The event log hides them (`python -m ops.events log`; add `--all` to see them).
3. **Recovery:**
   ```bash
   docker start lmops-staging-backend
   ```
   The next run after the alerts clear sends `Resolved: ...`, and the incident's timeline gets "Cleared by ...". Resolve it with the incident agent's key, as in item 12a's demo (step 7), or close the issue in GitHub.
4. **An approval waiting** (as the deployment agent, which asks for deploy approvals): ask for one by hand for `master`'s commit:
   ```bash
   PY=~/.local/share/lm-ops/venv/bin/python
   SHA=$(git -C ~/loan-manager rev-parse origin/master)
   $PY -m ops.console.call --url http://127.0.0.1:18101/mcp --key-file ~/.config/lm-ops/keys/deployment-agent-staging.key call request_approval "{\"action\": \"deploy\", \"target\": \"commit:$SHA\", \"reason\": \"item 12b demo: an approval push\"}"
   ```
   The next run sends `Approval needed: Deploy of commit ... waits for you`; tapping it opens the approval run. Then **reject** it in GitHub: the deployment agent sees the rejection and deploys nothing.
5. **A security alert:** six calls with a random key the server doesn't know:
   ```bash
   WRONG="lmops_$(python3 -c 'import secrets; print(secrets.token_hex(20))')"
   for i in 1 2 3 4 5 6; do curl -s -o /dev/null -w "%{http_code} " -X POST http://127.0.0.1:18103/mcp \
     -H "Authorization: Bearer $WRONG" \
     -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
     -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'; done; echo
   ```
   `401` six times; the next run sends `Security: Rejected keys: unknown on monitoring`.
6. **The heartbeat:** freeze, wait for the next 5-minute slot, unfreeze:
   ```bash
   $PY -m ops.events --env-file ~/.config/lm-ops/events.env freeze on --reason "item 12b demo: heartbeat"
   ```
   The check goes down with `paused: the freeze switch is on, so nothing is sent`, and you get Healthchecks' email. Then `freeze off` (same command); the next run brings it back up.
7. **Screenshots:** (1) your phone's notifications from steps 1 to 5 beside the dispatcher's terminal lines for them; (2) the check's page on healthchecks.io, with the pings and their bodies, the paused one included.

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
| `error: list_approvals: SERVER_DOWN` | The cicd server isn't running; alerts still go out, approvals wait until it's back |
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
| Event-driven agents | A dispatcher timer starts it; `incident_opened` hands an incident to the incident agent (item 13) |

## Limits

- **It runs while the laptop and the dispatcher run.** Healthchecks says when they don't; systemd services arrive in item 17.
- **Five-minute steps:** a push comes up to 5 minutes after an alert fires.
- **The record covers 7 days** and the newest 200 notifications. In a long storm, an older push can drop out; the server's once-a-week keys still stop it repeating.
- **The digest shows what's firing at that moment;** a medium alert that fired and cleared in the night isn't in it (the dashboards keep its history).
- **One person:** no escalation beyond Christopher, and one reminder per approval.
- **Not yet:** the daily drift check and the weekly repository-health check in design section 3 come with the items that build them (15 for drift).
