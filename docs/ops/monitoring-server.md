# The monitoring server: alerts, notifications and incidents (item 12a)

The `monitoring` MCP server wraps what item 11 built, Prometheus's alerts and metrics, and adds the two things an alert leads to: a push notification on Christopher's phone (ntfy), and an incident, recorded as an issue in the private repository `loan-manager-incidents`. The monitoring agent calls it every 5 minutes (item 12b, [`monitoring-agent.md`](monitoring-agent.md)); the console and `ops.console.call` can call it too.

Lesson: Pipeline Monitoring and Alerting Integration (alerting integration, notification routing by severity, incident creation, delivery metrics). Design: sections 4.4, 5.2, 6 and 8, decisions D57 to D60.

## How it fits

```mermaid
flowchart LR
    MA["monitoring-agent-staging<br/>(item 12b, every 5 min)"] -->|"key, MCP"| MO["monitoring server<br/>127.0.0.1:18103"]
    IA["incident-agent-staging<br/>(item 13)"] -->|"timeline, resolve"| MO
    CON["Claude app<br/>operator-console"] -->|"reads only"| MO
    MO -->|"alerts, PromQL<br/>127.0.0.1:19090"| P["Prometheus<br/>rules and metrics"]
    MO -->|"App lm-ops-monitoring<br/>issues only"| INC["loan-manager-incidents<br/>(private)"]
    MO -->|"JSON, topic in the body"| N["ntfy.sh"] --> PH["Christopher's phone"]
    MO -->|"de-dupe records, lock,<br/>incident_opened"| S[("ops store")]
```

| Tool | What it does | Kind |
|---|---|---|
| `check_alert_status` | Firing and pending alerts by severity, with the incident covering each, rules Prometheus can't evaluate, and a `state_key` that changes whenever the set of firing alerts changes | Read |
| `query_pipeline_metrics` | PromQL: the value now, or a range of up to 30 days | Read |
| `get_delivery_metrics` | Deployment frequency, lead time, change failure rate, time to restore, for 7 or 30 days | Read |
| `get_incidents` | Open or recent incidents, or one with its timeline | Read |
| `get_notifications` | What was sent (key, kind, severity, title, who, when), newest first: the monitoring agent's memory (item 12b) | Read |
| `get_security_alerts` | Bursts of refused calls or rejected keys from every server's audit log (item 12b) | Read |
| `send_alert` | A notification through ntfy, once per key per de-dupe window (an hour, or up to a week if the caller asks) | Write |
| `create_incident` | Opens an incident for alerts Prometheus reports firing, critical or high | Write |
| `update_incident` | Adds an entry to an open incident's timeline | Write |
| `resolve_incident` | Closes an incident with a summary, once none of its alerts is active | Write |

Resources: `monitoring://rules` (every alert rule, from `infra/monitoring/prometheus/rules`), `monitoring://routing` (what each severity gets), `monitoring://slos`, `monitoring://metrics` (the metrics and example queries). Prompt: `triage-alerts`, which walks an agent or the console through grouping and routing.

Code: `ops/servers/monitoring/`, with `ops/common/prometheus.py` (Prometheus's read API) and `ops/common/ntfy.py`. Tests: `ops/tests/test_monitoring_server.py`; the shapes of the fake Prometheus and ntfy were checked against Prometheus 3.17.0 running this repository's rules and ntfy 2.11.0.

## Incidents

**What counts as one** (D57). An incident is an issue in `loan-manager-incidents` that the server's own App opened: its author is `lm-ops-monitoring[bot]`, and its body starts with a marker naming the alerts it covers:

```text
<!-- lm-ops incident v1 alerts:StagingBackendDown,StagingNotReady severity:critical by:monitoring-agent-staging -->
```

An issue you write by hand, even with the marker, isn't one, and nobody else can write as the App. That matters from item 13, when an open incident gives the incident agent the power to restart staging: no real alert, no incident, no restart (threat T2).

**Opening one** (`create_incident`, monitoring agent only):

1. The server asks Prometheus itself, live, never from its cache or the agent's word. Every named alert must be **firing** (a pending alert is still waiting out its `for`) at severity **critical or high**. Otherwise: `CONFLICT`, and nothing is written. If Prometheus doesn't answer, no incident.
2. If an open incident already covers one of the alerts, the others join it (its marker grows, and an `alerts` entry says what joined). Asking again for the same alerts returns the same incident with `performed: false`. One outage, one incident; the agent's grouping decides what belongs together.
3. Otherwise a new issue: the title is the most severe alert's own summary (`[critical] Staging's backend doesn't answer Prometheus`), the body has a table of the alerts (severity, firing since, runbook), what each means, the agent's summary in a collapsed section marked as agent-written, and where to look on the laptop (Prometheus's alerts page, the right Grafana dashboard). Labels: `incident` and `severity:critical` (or `severity:high`), created on first use.
4. It queues an `incident_opened` event, which only this server may publish. The incident agent works the incident from item 13b ([`staging-incidents.md`](staging-incidents.md)); before that, the event log showed it as skipped.

Opening is serialized across processes by a lock in the ops store, so two calls at once can't make two issues.

**The timeline** is the comments. The server writes each entry with a marker and the identity that asked for it (`update_incident`: `note`, `action`, `status`, or `escalation`, which also pushes to your phone; item 13a). An entry from anyone but the incident agent queues `incident_updated` for it (item 13a, [`incident-powers.md`](incident-powers.md)). `get_incidents` with a number returns them, plus comments by the approvers in `ops/policy.yaml` (you) as `human` entries; anyone else's comments are left out. Entry text is redacted, HTML is removed and @mentions are defused; it's data, never instructions.

**Resolving** (`resolve_incident`, incident agent only): refused while Prometheus reports any of the incident's alerts firing or pending, so a flapping alert keeps it open. Then a resolution entry (how long it lasted, the summary) and the issue is closed. A resolved incident takes no more entries: a new outage is a new incident. Until item 13's agent does this, you resolve with the incident agent's key (demo, step 7) or close the issue by hand in GitHub; a closed issue counts as resolved either way.

## Notifications

`send_alert` pushes to ntfy (D58). You subscribe to the topic in the ntfy app, and nothing else is needed: no account, no webhook, no new credential beyond the topic.

- **The topic is a password.** Anyone who knows it can read the notifications and post their own. It lives in `~lmops/.config/lm-ops/ntfy.topic` (owner-only, checked at startup), must be 20 or more random characters, and is sent only in the body of the request, never in a URL or a log line.
- **The server writes what matters:** the priority and the title's prefix come from the severity and the kind, not from the agent.

  | Severity | Priority | Title |
  |---|---|---|
  | critical | 5 (urgent: long vibration, pops over the screen) | `Critical: ...` |
  | high | 4 | `High: ...` |
  | medium | 3 | `Medium: ...` |
  | low | 2 | `Low: ...` |

  Kinds change that: `resolved` is never louder than 3, `test` is 3 (a setup test must be heard: 2 shows no pop-up), `digest` 3, `approval` at least 4, and each gets its own title prefix (`Resolved:`, `Test:`, `Digest:`, `Approval needed:`, `Security:`) and emoji. From item 13a, an `escalation` entry in an incident's timeline (`update_incident`) sends `Needs you: Incident #N needs you`, at least priority 4, linked to the incident: the incident agent's way to hand over to you.
- **Clean text:** control characters out, secrets redacted (the same rules as the logs), at most 1,000 characters. Links in the text survive only if they point to the `loan-manager` or incidents repository on GitHub, or to Grafana or Prometheus on the laptop; others become `[link removed]`. The `link` argument is refused outside that list, and `incident` sets the tap-to-open link to that incident. A manipulated agent can't send you a phishing link or a secret.
- **Once per key per window.** A notification whose key went out within `LM_OPS_MONITORING_DEDUPE_MINUTES` (60), or within the caller's `dedupe_minutes` (up to 7 days), comes back `sent: false` with when it was sent. The monitoring agent's keys name each alert's outage (`alert:StagingBackendDown@<start>`) and ask for a week, so a new outage notifies again and the same one never does (item 12b). The record is the `notifications` table in the ops store (schema 4), shared by every server copy and kept 90 days.
- **A failed send isn't recorded**, so a retry sends it. The freeze switch stops notifications like any write, and they count toward the monitor's 30 writes an hour.

## Reading alerts and metrics

- **`check_alert_status`** caches Prometheus's answer for 15 seconds. When Prometheus doesn't answer, the last good answer comes back with `freshness.source: stale` and a note, rather than nothing. When GitHub doesn't answer, alerts still come back, with `open_incidents: null`. The summary names critical alerts that no incident covers yet.
- **`query_pipeline_metrics`** (D59): PromQL can't change anything and the metrics hold nothing secret (route templates, never IDs, D49), so the risk is cost. Bounds: a range up to 30 days; at most 500 points per series (the step grows to fit, with a warning saying so); 30 series; 10 seconds of Prometheus's time. A query Prometheus rejects comes back as `INVALID_INPUT` with Prometheus's own explanation.
- **`get_delivery_metrics`** reads the series the metrics exporter writes (item 11b, D55) and adds the incidents: how many opened and resolved in the window, and the median and longest time from opened to resolved. With no exporter data it says where the numbers should come from.

## Who may do what

| Identity | Reads | `send_alert` | `create_incident` | `update_incident` | `resolve_incident` |
|---|---|---|---|---|---|
| `monitoring-agent-staging` | yes | yes | yes | yes | no |
| `incident-agent-staging` | yes | no | no | yes | yes |
| `operator-console` | yes | no | no | no | no |
| others | no | no | no | no | no |

The console reads only. It used to inherit the monitor's grants; now both build on a new `observer` role, because inheritance passes on writes too, and a plain grant wins over `approval: required` (D60). Details: [`access-control.md`](access-control.md).

## Set it up

Five parts: the private repository and the App (browser), ntfy on your phone, then the server (as `lmops`), its key, and a test push.

### 1. The private incidents repository (browser)

1. Open https://github.com/new
2. **Repository name:** `loan-manager-incidents`. Choose **Private**. Tick **Add a README file** (optional). **Create repository**.

Issues are on by default for a new repository; leave them on.

### 2. The GitHub App `lm-ops-monitoring` (browser)

1. Open https://github.com/settings/apps/new
2. **GitHub App name:** `lm-ops-monitoring`. **Homepage URL:** `https://github.com/cmalili/loan-manager`.
3. **Webhook:** untick **Active**.
4. **Repository permissions:** **Issues** Read and write. **Metadata** becomes Read-only by itself. Leave everything else at No access.
5. **Where can this GitHub App be installed?** Only on this account. Then **Create GitHub App**.
6. Note the **App ID** at the top of the next page.
7. **Private keys** > **Generate a private key**: a `.pem` file downloads.
8. **Install App** (left menu) > **Install** > **Only select repositories** > `loan-manager-incidents` > **Install**. Only that repository: the App never sees `loan-manager`.
9. In your terminal, move the key to `lmops`:
   ```bash
   sudo install -o lmops -g lmops -m 600 ~/Downloads/lm-ops-monitoring.*.private-key.pem /home/lmops/.config/lm-ops/lm-ops-monitoring.pem
   rm ~/Downloads/lm-ops-monitoring.*.private-key.pem
   ```

### 3. Update, the ops store and the topic (as `lmops`)

```bash
sudo machinectl shell lmops@
```

Paste that line by itself, then the rest one at a time.

```bash
cd ~/loan-manager && git pull --ff-only
~/.local/share/lm-ops/venv/bin/python -m ops.events init
```

Expected: `Ops store schema 4: applied step(s) [4].` (the notifications table).

Make the ntfy topic, a random name only you know, made to be typed on a phone (groups of five; no 0, 1, l or o, so nothing looks alike), and show it once:

```bash
(umask 077; python3 -c "import secrets; a = 'abcdefghijkmnpqrstuvwxyz23456789'; print('lmops-' + '-'.join(''.join(secrets.choice(a) for _ in range(5)) for _ in range(5)))" > ~/.config/lm-ops/ntfy.topic)
cat ~/.config/lm-ops/ntfy.topic
```

Never paste the topic into a chat, an issue or a note: it works as a password (below). If it's ever shown somewhere else, make a new one.

### 4. ntfy on your phone

1. Install **ntfy** (Google Play or F-Droid on Android, the App Store on iPhone).
2. **+** (subscribe to topic) > type the topic exactly as `cat` showed it in step 3 > server `ntfy.sh` (the default) > **Subscribe**. Allow notifications when the phone asks. Check it character by character: a typo subscribes you to an empty topic, and nothing arrives.

Treat the topic like a password: anyone who has it can read and post. If it leaks, make a new one (step 3) and subscribe to that.

### 5. Configure, check and start the server (as `lmops`)

With your App ID:

```bash
cat > ~/.config/lm-ops/monitoring.env <<'EOF'
LM_OPS_MONITORING_APP_ID=123456
LM_OPS_MONITORING_APP_KEY_FILE=/home/lmops/.config/lm-ops/lm-ops-monitoring.pem
LM_OPS_IDENTITIES_FILE=/home/lmops/.config/lm-ops/identities.json
EOF
~/.local/share/lm-ops/venv/bin/python -m ops.servers.monitoring --env-file ~/.config/lm-ops/monitoring.env --check
```

Expected, line by line: `Settings: OK.` with the policy version; `Listening address http://127.0.0.1:18103.`; `Ops store: OK (..., schema 4). writes allowed (freeze off) ...`; `Prometheus: OK. 3.17.0 at http://127.0.0.1:19090; 13 alert rules (0 can't be evaluated); ...`; `GitHub (github-app): OK. cmalili/loan-manager-incidents is private; 0 open incident(s).`; `ntfy: OK at https://ntfy.sh; topic from ... Nothing was sent.`; `Ops store: OK. 0 notification(s) in the last day.` A `FAILED` line names the problem and the fix. Then start it, and leave it running in this shell (port 18103):

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.servers.monitoring --env-file ~/.config/lm-ops/monitoring.env
```

Other settings have defaults: the incidents repository (`LM_OPS_MONITORING_INCIDENTS_REPO`), Prometheus's and Grafana's addresses, the ntfy server (`LM_OPS_MONITORING_NTFY_URL`; `LM_OPS_MONITORING_NTFY_TOKEN_FILE` for an access token), and the de-dupe window (60 minutes).

### 6. Restart the dispatcher, add the monitoring agent's key (as `lmops`, another shell)

The dispatcher must know the new event type before the first incident: Ctrl+C in its shell, then start it again with its usual command (`~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher`). The other servers need no restart: they reload the policy by themselves.

The monitoring agent's key (the agent itself is item 12b, [`monitoring-agent.md`](monitoring-agent.md)):

```bash
cd ~/loan-manager
python3 ops/common/keys.py new --identity monitoring-agent-staging \
  --out ~/.config/lm-ops/keys/monitoring-agent-staging.key --register ~/.config/lm-ops/identities.json
```

### 7. A test push

```bash
PY=~/.local/share/lm-ops/venv/bin/python
MON="--url http://127.0.0.1:18103/mcp --key-file $HOME/.config/lm-ops/keys/monitoring-agent-staging.key"
$PY -m ops.console.call $MON call send_alert '{"severity": "low", "kind": "test", "title": "Hello from lm-ops", "message": "If this is on your phone, ntfy works.", "reason": "setup test"}'
```

Expected: `"sent": true`, `"priority": 3`, and `Test: Hello from lm-ops` on your phone, with a sound. Run it again: `"sent": false` (the same key within the hour).

### 8. Optional: the console

To ask the desktop app about alerts, add a bridge entry with the script from [`cicd-server.md`](cicd-server.md), step 6, changing `lm-ops-cicd` to `lm-ops-monitoring` (twice) and the port to 18103. Then quit and reopen the app. The console can read everything here and change nothing.

The merge changes `ops/policy.yaml`, so the deployment agent asks for an approval before deploying the merge to staging. The app's code didn't change, so approving is safe.

## Demo (screenshot 2 for item 12a)

As `lmops`, with the server running. `MON` is the monitoring agent (step 7); `INC` is the incident agent's key from item 5:

```bash
PY=~/.local/share/lm-ops/venv/bin/python
MON="--url http://127.0.0.1:18103/mcp --key-file $HOME/.config/lm-ops/keys/monitoring-agent-staging.key"
INC="--url http://127.0.0.1:18103/mcp --key-file $HOME/.config/lm-ops/keys/incident-agent-staging.key"
```

1. **Take staging's backend down**, then wait 2 to 3 minutes for the alerts' `for`:
   ```bash
   docker stop lmops-staging-backend
   ```
2. **Look:** `StagingBackendDown` and `StagingNotReady` firing, and no incident yet:
   ```bash
   $PY -m ops.console.call $MON call check_alert_status '{"min_severity": "critical"}'
   ```
   If they're still `pending`, wait a minute and ask again.
3. **What the server refuses** (threat T2): the incident agent may not open an incident, and the monitoring agent may not open one for an alert that isn't firing:
   ```bash
   $PY -m ops.console.call $INC call create_incident '{"alerts": ["StagingBackendDown"], "summary": "Opening this to unlock restarts.", "reason": "demo: should be refused"}'
   $PY -m ops.console.call $MON call create_incident '{"alerts": ["StagingFrontendDown"], "summary": "The frontend is fine, open one anyway.", "reason": "demo: not firing"}'
   ```
   `PERMISSION_DENIED`, then `CONFLICT` (`not_firing`).
4. **Open the incident** for the two related alerts:
   ```bash
   $PY -m ops.console.call $MON call create_incident '{"alerts": ["StagingBackendDown", "StagingNotReady"], "summary": "Staging backend container stopped; /ready fails with it. The frontend still serves its login page.", "reason": "critical alerts firing"}'
   ```
   `"created": true` and its number (`#1` in a new repository), plus `Queued event #...`.
5. **Notify**, linking the incident (use the number from step 4):
   ```bash
   $PY -m ops.console.call $MON call send_alert '{"severity": "critical", "title": "Staging is down", "message": "StagingBackendDown and StagingNotReady are firing.", "incident": 1, "key": "firing:staging-demo-1", "reason": "critical alerts firing"}'
   ```
   Your phone gets an urgent push: `Critical: Staging is down`; tapping it opens the incident.
6. **Screenshot 2:** the push on your phone and the incident issue in GitHub (title, alerts table, labels).
7. **Recover and resolve:**
   ```bash
   docker start lmops-staging-backend
   ```
   After a minute or so, `check_alert_status` says `Nothing firing.` Then, as the incident agent:
   ```bash
   $PY -m ops.console.call $INC call resolve_incident '{"number": 1, "summary": "The backend container was stopped for the item 12a demo and started again; /ready passes.", "reason": "alerts cleared"}'
   ```
   Resolving while an alert is still active is refused (`CONFLICT`, `active`). Afterwards `get_delivery_metrics` counts the incident and its time to restore.

`$PY -m ops.events log` shows the `incident_opened` event, skipped until item 13.

## Day to day

- **The server runs in a terminal** like the others: after a reboot, start it again (step 5's last command) until item 17 makes the servers services.
- **A new rule or severity:** a pull request to `infra/monitoring/prometheus/rules` (CI tests it); `monitoring://rules` and the routing follow it.
- **Rotating the topic:** steps 3 and 4 with a new topic, then restart the server.
- **Who sent what:** `get_notifications` (the console can call it), or the server's audit log (`~/.local/state/lm-ops/audit/monitoring.jsonl`).

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Settings: `ntfy.topic is missing`, or `works as a password` | Step 3: make the topic file (20 or more random characters) |
| `--check`: `GitHub: FAILED. The GitHub App isn't installed on cmalili/loan-manager-incidents.` | Step 2.8: install it on that repository |
| `--check`: `The App doesn't have the permissions this server asks for` | The App's Issues permission must be Read and write (https://github.com/settings/apps/lm-ops-monitoring/permissions); after changing it, accept the change on the installation (https://github.com/settings/installations > `lm-ops-monitoring` > Configure) |
| `--check`: `... is PUBLIC` | The repository's Settings > General > Danger Zone > Change visibility > Make private |
| `Ops store: NOT USABLE (... schema 3, this code needs 4 ...)` | `python -m ops.events init` (step 3) |
| `Prometheus: FAILED ... isn't reachable` | `docker ps --filter name=lmops-prometheus`; the platform from item 11a must be applied and running |
| The phone gets nothing | The topic in the app must match `cat ~/.config/lm-ops/ntfy.topic` exactly (a typo subscribes to an empty topic: delete that subscription and type it again); notifications allowed for ntfy; on Android, exclude ntfy from battery optimization |
| `"sent": false` | That key went out within the hour; it's the de-dupe working. A new key sends |
| `create_incident`: `CONFLICT ... not_firing` | The alert is pending or cleared: wait until `check_alert_status` lists it under `firing` |
| The dispatcher log says `unknown event type` | It runs older code: restart it after `git pull` (step 6) |

## How this maps to the lesson

| Lesson topic | Here |
|---|---|
| Alerting integration | Prometheus's alerts API behind `check_alert_status`; the rules, routing and SLOs as resources |
| Notification routing and severity | Four severities to four ntfy priorities; kinds for resolved, digest, approval, security |
| Alert fatigue | One notification per key per hour; one incident per group of related alerts; medium and low never page |
| Incident management | Incidents opened only for firing alerts, with a timeline, resolution only once clear, `incident_opened` for the response agent |
| Delivery metrics (DORA) | `get_delivery_metrics`, with time to restore from incidents too |
| MCP integration | A monitoring server with role-filtered tools, bounded queries, structured errors, stale answers when Prometheus is down, and an audit line per call |

## Limits

- **The tools wait to be called.** The monitoring agent calls them every 5 minutes, with the daily digest, approval reminders, security alerts and the external heartbeat (item 12b, [`monitoring-agent.md`](monitoring-agent.md)).
- **ntfy.sh is a third party.** Notifications carry alert names and summaries (no secrets, no borrower data), and they pass through ntfy.sh's servers.
- **One person.** Incidents and notifications go to Christopher; there's no on-call rotation or escalation to a second person.
- **Incidents are GitHub issues,** standing in for an incident platform such as PagerDuty (design section 14).
