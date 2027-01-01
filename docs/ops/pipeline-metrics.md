# CI and delivery metrics (item 11b)

How CI has been doing and how staging deploys go, in Prometheus and Grafana: success ratios, run and queue times, whether master is red and for how long, and the four DORA measures for staging (deployment frequency, lead time, change failure rate, time to restore). Alert rules watch the pipeline and the deploys. Item 11a set up Prometheus and Grafana ([`monitoring.md`](monitoring.md)); item 12's monitoring agent reads the firing alerts and notifies.

Lesson: Pipeline Monitoring and Alerting Integration (pipeline metrics, delivery metrics, alert rules, dashboards). Design: sections 4.2, 4.4, 8 and 9, decisions D52 to D56.

## How the numbers reach Grafana

```mermaid
flowchart LR
    GH["GitHub Actions<br/>run history"] -->|"App lm-ops-cicd"| CICD["cicd server<br/>get_ci_metrics"]
    STORE[("ops store<br/>deploy history")]
    D["dispatcher<br/>every 5 minutes"] -->|"starts"| X["metrics exporter<br/>(metrics-exporter)"]
    X -->|"one MCP call"| CICD
    X -->|"read"| STORE
    X -->|"writes"| F["ci.prom, delivery.prom<br/>(owner-only files)"]
    F -->|"mounted read-only"| N["lmops-ops-metrics<br/>node_exporter, textfile only"]
    P["Prometheus<br/>rules"] -->|"scrape ops-metrics:9100"| N
    G["Grafana<br/>Pipeline, Delivery"] -->|"PromQL"| P
```

- **The cicd server does the counting** (D52). One read tool, `get_ci_metrics`, reads GitHub's run history for `ci.yml` and works out the numbers over fixed windows: the last 7 days and the 7 days before. Prometheus gets gauges, not a counter per run, because the laptop sleeps and Prometheus is new: counted runs would go missing, while GitHub keeps the history. Every export starts again from that history, so a night with the laptop closed costs nothing but a gap in the graphs. The credential stays in the server, and one call per export is one audit line.
- **The exporter writes files** (D53). It runs as its own read-only identity, `metrics-exporter`, started by the dispatcher every 5 minutes (as the poller is). It asks `cicd` for the CI numbers, reads the deploy history from the ops store, and replaces `~/.local/state/lm-ops/metrics/ci.prom` and `delivery.prom` in one step each (and, since item 14b, `repo.prom` from the git server: [`repo-health.md`](repo-health.md)). Containers can't reach the laptop's 127.0.0.1 (D48), so instead of serving HTTP, the files are mounted into node_exporter, which serves them on the monitoring network only, with every collector but the textfile one off. Both files are owner-only; node_exporter reads them as root inside its container, which is `lmops` on the host (as Grafana reads its password file, D51).
- **Old numbers are never passed off as new.** A file the exporter can't refresh keeps its old contents, and its age raises `OpsMetricsStale` after 15 minutes. When GitHub doesn't answer and the cicd server falls back to cached data, `ci.prom` isn't rewritten either.
- **Labels stay bounded.** Branch names never become labels: runs are `master` or `branches` (all the others). Job names are labelled `ci_job`, because Prometheus owns the `job` label.

## What's measured

### CI (`ci.prom`)

| Metric | Meaning |
|---|---|
| `lmops_ci_runs{branch, window, result}` | Finished attempts in the window: `success`, `failure` (also timed out, couldn't start) or `cancelled` |
| `lmops_ci_success_ratio{branch, window}` | success / (success + failure); cancelled runs don't count |
| `lmops_ci_run_duration_seconds{branch, window, quantile}` | Run time, start to end: median (`0.5`) and 95th percentile (`0.95`) |
| `lmops_ci_job_queue_seconds{window, quantile}`, `lmops_ci_queue_jobs` | How long jobs waited for a runner (queued to started), and how many jobs that comes from |
| `lmops_ci_job_runs{ci_job, result}`, `lmops_ci_job_duration_seconds{ci_job, quantile}` | Each job of the last 7 days: passed, failed, how long |
| `lmops_ci_master_red` | 1 if the newest finished run on master failed, 0 if it passed |
| `lmops_ci_master_red_since_timestamp_seconds` | When master turned red (only while it is) |
| `lmops_ci_master_last_success_timestamp_seconds` | When a run on master last passed |
| `lmops_ci_runs_excluded`, `lmops_ci_history_truncated` | Runs left out (test/ branches), and 1 if GitHub had more runs than are read |

How they're counted:

- **Windows:** `7d` is runs created in the last 7 days; `prev_7d` the 7 days before. Each attempt counts in its run's window.
- **Every attempt counts** (D54): a run that failed and passed on a rerun is one failure and one success. Counting only the final result would hide flaky tests, which is what the incident agent reruns.
- **`test/` branches are left out** (D54): they fail on purpose, to show the agents at work.
- **Quantiles** are nearest-rank: always a time a run actually took.
- **Queue and job times** come from the latest attempt of the week's newest 100 runs.
- **Master is red** when its newest finished run failed. It turned red when the first failed run after the last success ended. Master's last 30 days of runs also go to the exporter, for lead time.

### Delivery (`delivery.prom`)

From the ops store's deployments (item 10a), for staging, over 7 and 30 days (D55):

| Metric | Meaning |
|---|---|
| `lmops_delivery_deployments{kind, status, window}` | Deployments that ended: `deploy` or `rollback`; `succeeded`, `reverted` or `failed` |
| `lmops_delivery_change_failure_ratio{window}` | (Reverted deploys + rollbacks) / deploys that reached staging (succeeded + reverted). A deploy that failed before the switch never reached staging, so it's left out |
| `lmops_delivery_lead_time_seconds{window, quantile}`, `..._deployments` | From the commit to running on staging, for successful deploys of master commits (median, 90th percentile, how many) |
| `lmops_delivery_last_lead_time_seconds{part}` | The newest successful deploy: `total`, then `ci` (commit to CI passing on master) and `release` (CI passing to deployed, which includes any wait for Christopher's approval) |
| `lmops_delivery_time_to_restore_seconds{window, quantile}` | For a reverted deploy: from the switch to the new version until the previous one was back (median and longest) |
| `lmops_delivery_last_deployment_timestamp_seconds{kind, status}` | When the newest deployment of each kind and result ended |
| `lmops_delivery_deployment_running` | 1 while a deployment runs |

## Alert rules

`infra/monitoring/prometheus/rules/pipeline.yml`, unit-tested in `prometheus/tests/pipeline_test.yml` (CI runs every rule test with promtool).

| Alert | Fires when | For | Severity |
|---|---|---|---|
| `MasterRed` | master has been red for over an hour | | high |
| `PipelineSuccessLow` | under 95% of master's attempts passed in 7 days, with at least 5 finished | 15 min | medium |
| `SlowBuilds` | this week's 95th percentile run time is over 1.5 times last week's, with at least 5 runs in each | 1 h | low |
| `CIQueueSlow` | jobs waited over 5 minutes for a runner at the 95th percentile, with at least 10 jobs | 1 h | low |
| `OpsMetricsStale` | a metrics file is over 15 minutes old, or node_exporter can't parse one | | medium |
| `StagingDeployFailed` | a deploy ended reverted or failed within the last hour | | high |
| `StagingRolledBack` | a rollback finished within the last hour | | high |
| `PlatformApplyFailed` | an approved Terraform apply failed within the last hour (item 15b) | | high |

The two objectives from the design are 95% of master's runs passing over 7 days, and jobs waiting under 5 minutes for a runner at the 95th percentile. The minimum counts keep one failure among three runs from raising an alert.

**Severity levels** (D56) follow the design's four, which item 12 routes: critical (urgent push and an incident), high (push), medium (daily digest), low (dashboard only). Item 11a's staging rules used `warning`; they now say high (`StagingHighErrorRate`) and medium (`StagingSlowResponses`, `MonitoringTargetDown`).

## The dashboards

Grafana > Dashboards > Loan Manager:

- **Pipeline:** master GREEN or RED and for how long, the last passing run, pipeline alerts firing, the age of `ci.prom`; success ratios for master (against the 95% objective) and other branches, attempts by result; run times this week and the week before, queue time against its 5-minute objective, and a table of jobs with their failures and times.
- **Delivery:** deploys in 7 and 30 days, median lead time, change failure rate, median time to restore, whether a deploy is running; the last deploy and its lead time in parts; deploys and lead time over time; delivery alerts.

Both are read-only in Grafana, like Staging: a change goes through a pull request (D50).

The numbers are also one question away in the Claude desktop app: the console's `@read` grant includes `get_ci_metrics`, so "How has CI done this week?" gets the tool's summary.

## Set it up (as `lmops`)

```bash
sudo machinectl shell lmops@
```

Paste that line by itself, then the rest one at a time.

1. **Update, and restart the cicd server** (Ctrl+C in its terminal; the new tool needs the new code, while the policy and identities reload by themselves):
   ```bash
   cd ~/loan-manager && git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
   ```
2. **The exporter's identity and settings** (another `lmops` terminal, in `~/loan-manager`):
   ```bash
   python3 ops/common/keys.py new --identity metrics-exporter \
     --out ~/.config/lm-ops/keys/metrics-exporter.key --register ~/.config/lm-ops/identities.json
   cat > ~/.config/lm-ops/metrics-exporter.env <<'EOF'
   LM_OPS_AGENT_IDENTITY=metrics-exporter
   LM_OPS_AGENT_KEY_FILE=~/.config/lm-ops/keys/metrics-exporter.key
   EOF
   ```
3. **Check** (fetches and computes, writes nothing):
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.metrics.exporter --env-file ~/.config/lm-ops/metrics-exporter.env --check
   ```
   Expected: the identity, `Folder: /home/lmops/.local/state/lm-ops/metrics (writable)`, `CI: OK.` with the summary (master green, last 7 days' ratios and times), `Ops store: OK.`, and `Check passed: nothing written.`
4. **The first export** (Terraform checks that it happened):
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.metrics.exporter --env-file ~/.config/lm-ops/metrics-exporter.env
   ls -l ~/.local/state/lm-ops/metrics
   ```
   `ci.prom: … samples; delivery.prom: … samples`, and two `-rw-------` files.
5. **Plan:**
   ```bash
   terraform -chdir=infra/terraform/platform plan -out=ops-metrics.tfplan
   ```
   `Plan: 4 to add, 0 to change, 2 to destroy.` That's node_exporter's image and container, plus Prometheus and Grafana replaced because their configuration changed (new rules, the new scrape job, the new dashboards). Their data volumes stay.
6. **Back up the state and apply:**
   ```bash
   infra/terraform/backup-state.sh ~/.local/state/lm-ops/terraform/platform.tfstate
   terraform -chdir=infra/terraform/platform apply ops-metrics.tfplan
   ```
7. **Turn on the timer:** add the exporter to the dispatcher's settings, then restart the dispatcher (Ctrl+C in its terminal):
   ```bash
   echo 'LM_OPS_EVENTS_METRICS_EXPORTER_ENV=~/.config/lm-ops/metrics-exporter.env' >> ~/.config/lm-ops/events.env
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```
   Every 5 minutes it runs the exporter. A successful export isn't printed in `python -m ops.events log` (a failed one is); `log --all` shows every one.
8. **Look:** `docker ps` shows `lmops-ops-metrics` `Up … (healthy)`; http://localhost:19090/targets lists `ops-metrics` UP; Grafana (http://localhost:13001) has Pipeline and Delivery under Loan Manager.

The merge changes the policy and Terraform, so the deployment agent asks for an approval before it deploys the merge to staging. The app's code didn't change, so approving is safe, and that deploy shows on the Delivery dashboard.

## Demo (screenshot 2 for item 11b)

1. **Pipeline:** master GREEN, the success ratios for master and the other branches, run times this week and the week before, the queue time, and the jobs table.
2. **Delivery:** deploys, the last deploy's lead time in parts (the approval wait shows in "CI passing to deployed"), a change failure rate that isn't zero (item 10a's demo deploy #2 failed its checks and was reverted), and that revert's time to restore.
3. Optionally, in the desktop app: "How has CI done this week?"

The alert rules can't be shown firing without breaking master. Their unit tests are the evidence: the CI step "Check the monitoring configuration" runs them on made-up data.

## Day to day

- **A new rule or dashboard:** a pull request; CI checks the configuration and runs the rule tests. After merging: pull, plan, apply.
- **The windows, the exclusions, the sample sizes:** constants at the top of the metrics section in `ops/servers/cicd/service.py`.
- **Exporting by hand:** step 4's command, at any time.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check`: `CI: … AGENT_KEY_REJECTED` | Step 2's `--register` didn't happen: `python3 ops/common/keys.py list --identities-file ~/.config/lm-ops/identities.json` |
| `--check`: `CI: … unknown tool` or `PERMISSION_DENIED` | The cicd server runs the old code: restart it after `git pull` (step 1) |
| `CI: … UNREACHABLE` | The cicd server isn't running |
| `CI: GitHub isn't answering` | GitHub's API is failing; `ci.prom` keeps the last good numbers, and `OpsMetricsStale` fires if it lasts 15 minutes |
| Plan: `Run the metrics exporter once first` | Step 4 |
| `ops-metrics` DOWN on the targets page | `docker ps -a`; `docker logs lmops-ops-metrics` |
| `OpsMetricsStale` firing | The dispatcher isn't running, or its settings lack the exporter (step 7): `python -m ops.events log --all` shows the `export_metrics` lines |
| A panel says NO DATA | No export since the files were set up, or the series has no data yet (no deploy in 30 days, no reverted deploy) |

## How this maps to the lesson

| Lesson topic | Here |
|---|---|
| Pipeline metrics | Success ratio, run time and queue time from the CI platform's API, master's state |
| Delivery metrics (DORA) | Deployment frequency, lead time, change failure rate, time to restore, from the deploy history |
| Objectives and alerting | 95% of master's runs over 7 days; queue time under 5 minutes; alerts with severities and minimum counts, unit-tested |
| Monitoring the monitoring | `OpsMetricsStale`, `MonitoringTargetDown`; stale data never overwrites the files |
| Dashboards | Pipeline and Delivery, provisioned from the repository |
| MCP integration | The exporter is an MCP client of the cicd server with its own read-only identity; the console asks the same tool; item 12a's monitoring server reads Prometheus |

## Limits

- **One laptop:** while it sleeps nothing is exported. The windows are recomputed from GitHub's history, so the numbers are right again at the next export; the graphs just have gaps.
- **A rerun counts in its run's window,** even if it happened days later.
- **Queue and job times** use the latest attempt of the week's newest 100 runs.
- **Lead time** covers deploys of master commits from the last 30 days of CI history; a deploy of a branch commit (an approved test) has none.
- **Time to restore** covers reverted deploys only. Outages of staging itself get one when incidents arrive (item 13).
- **Notifications:** the monitoring server sends them (item 12a, [`monitoring-server.md`](monitoring-server.md)), when the monitoring agent decides (item 12b, [`monitoring-agent.md`](monitoring-agent.md)): master red, failed deploys and rollbacks as pushes, the medium ones in the daily digest.
