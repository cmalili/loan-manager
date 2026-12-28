# Monitoring: Prometheus and Grafana (item 11a)

Prometheus collects staging's metrics and evaluates alert rules; Grafana shows them. Both run under lmops's rootless Docker, defined in the Terraform `platform` configuration, with their configuration in `infra/monitoring` (mounted read-only). Item 11b added the CI and delivery metrics, their alerts and two more dashboards ([`pipeline-metrics.md`](pipeline-metrics.md)); item 12's monitoring agent reads the firing alerts and notifies; item 14b added the Repository dashboard and its two rules ([`repo-health.md`](repo-health.md)).

Lesson: Pipeline Monitoring and Alerting Integration (metrics, health probes, alert rules, dashboards). Design: sections 4.4 and 9, decisions D48 to D51.

## What runs

```mermaid
flowchart LR
    subgraph staging["lmops-staging network"]
        B["backend<br/>API :8000, metrics :9100"]
        F["frontend :3000"]
        DB[(database)]
    end
    subgraph monitoring["lmops-monitoring network"]
        P["Prometheus<br/>rules, 30 days of data"]
        X["blackbox exporter"]
        G["Grafana"]
    end
    P -->|"scrape :9100"| B
    P -->|"probe /ready, /login"| X
    X --> B
    X --> F
    G -->|PromQL| P
    H["Christopher's browser,<br/>the monitoring server (item 12)"] -->|"127.0.0.1:19090"| P
    H -->|"127.0.0.1:13001"| G
```

| Container | Image (pinned by digest) | Reached at | Networks |
|---|---|---|---|
| `lmops-prometheus` | `prom/prometheus:v3.17.0` | 127.0.0.1:19090 | monitoring, staging |
| `lmops-blackbox` | `prom/blackbox-exporter:v0.30.0` | not published | monitoring, staging |
| `lmops-grafana` | `grafana/grafana:13.4.0` | 127.0.0.1:13001 | monitoring |
| `lmops-ops-metrics` (item 11b) | `prom/node-exporter:v1.13.1` | not published | monitoring |

- **Containers can't reach the host's 127.0.0.1** under rootless Docker, which keeps them away from the ops servers, n8n and everything else listening there. So everything Prometheus scrapes runs in a container on one of its networks, and only Prometheus and Grafana publish a port, on 127.0.0.1 (D48).
- **The backend's metrics have their own port.** `METRICS_PORT=9100` serves `/metrics` on a port that's never published; the API's port answers 404 for `/metrics`. Without `METRICS_PORT` nothing is served, so production behind a proxy can't expose metrics by accident. They listen on 127.0.0.1 unless `METRICS_ADDR` says otherwise; the containers server sets `METRICS_ADDR=0.0.0.0` inside staging's container so Prometheus reaches it over the Docker network (D49).
- **Labels carry route templates, never paths:** `/api/v1/borrowers/{borrower_id}`, not an ID. Requests that match no route share the label `unmatched`.
- **Probes from outside the app.** The blackbox exporter checks `/ready` (which also checks the database) and the frontend's login page, the way a load balancer would.
- **Configuration from the repository.** A change to a file under `infra/monitoring/prometheus`, `blackbox` or `grafana` replaces that container at the next apply (a `lmops.config-hash` label); Prometheus and Grafana keep their data volumes. Grafana also rereads the dashboard files every 30 seconds, and it can't save edits made in its UI, so a dashboard changes through a pull request (D50).
- **Grafana stays local:** sign-in required (admin, password from `~lmops/.config/lm-ops/grafana-admin.password`), no sign-up, no anonymous access, and no calls to grafana.com (update checks, plugin installs, usage reports, news). Prometheus's API is read-only: no admin or lifecycle endpoints.

### What's measured

| Metric | From | Meaning |
|---|---|---|
| `loan_manager_http_requests_total{method, route, status}` | backend | Requests answered, by route template and status code |
| `loan_manager_http_request_duration_seconds` | backend | Response times (histogram), by route template |
| `process_*` | backend | The API process: memory, CPU, open files |
| `up{job}` | Prometheus | 1 if the last scrape of that target worked |
| `probe_success{instance}`, `probe_duration_seconds` | blackbox exporter | Whether `/ready` and `/login` answered 2xx, and how fast |

### Alert rules

`infra/monitoring/prometheus/rules/staging.yml`. Each has unit tests (`prometheus/tests/staging_test.yml`) that CI runs with `promtool test rules`: made-up series in, the alerts that should fire (and when) out.

| Alert | Fires when | For | Severity | Runbook (item 13) |
|---|---|---|---|---|
| `StagingBackendDown` | Prometheus can't scrape the backend | 2 min | critical | staging-down |
| `StagingNotReady` | `/ready` fails (usually the database) | 2 min | critical | database-down |
| `StagingFrontendDown` | the login page fails | 2 min | critical | staging-down |
| `StagingHighErrorRate` | more than 5% of requests answer 5xx | 5 min | high | high-error-rate |
| `StagingSlowResponses` | the 95th percentile of response times is above 1 s | 10 min | medium | |
| `MonitoringTargetDown` | the blackbox exporter, Grafana or node_exporter (`ops-metrics`) doesn't answer | 5 min | medium | |

The `for` durations keep a single failed scrape or a deploy's few seconds of downtime from raising an alert. Severities are the design's four levels (D56): critical, high, medium and low; item 11a's first version said `warning` for the last three rules. Prometheus only evaluates the rules. The monitoring server sends notifications (ntfy) and opens incidents (item 12a, [`monitoring-server.md`](monitoring-server.md)); the monitoring agent calls it on its own from item 12b. The pipeline and delivery rules are in [`pipeline-metrics.md`](pipeline-metrics.md).

### The Staging dashboard

Grafana > Dashboards > Loan Manager > **Staging**: up/down for the backend, `/ready` and the frontend; firing alerts; requests per minute; the server-error ratio; requests by route; responses by status; the 95th percentile of response times by route; probe durations; a table of pending and firing alerts; the backend's memory.

## Set it up (as `lmops`)

Do step 1 before the merge is deployed: the backend only gets `METRICS_PORT` from a restarted containers server. This merge changes CI and Terraform (risk 7), so the deployment agent asks for your approval before deploying it, once master's CI passes: approve it in GitHub after step 1, and the agent deploys within a couple of minutes.

```bash
sudo machinectl shell lmops@
```

1. **Update, and restart the containers server** (Ctrl+C in its terminal, then):
   ```bash
   cd ~/loan-manager && git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
   ```
2. **Grafana's admin password**, typed at a hidden prompt (choose one; you'll sign in with it):
   ```bash
   (umask 077; read -rsp "Grafana admin password: " pw && echo && printf '%s' "$pw" > ~/.config/lm-ops/grafana-admin.password; unset pw)
   ls -l ~/.config/lm-ops/grafana-admin.password
   ```
   `-rw-------`. Grafana reads it only when it creates its database, at its first start. To change the password later, run the line above again, then:
   ```bash
   docker exec -i lmops-grafana grafana cli admin reset-admin-password --password-from-stdin < ~/.config/lm-ops/grafana-admin.password
   ```
3. **Plan.** It should add 9 resources and change nothing else:
   ```bash
   cd ~/loan-manager
   terraform -chdir=infra/terraform/platform plan -out=monitoring.tfplan
   ```
   `Plan: 9 to add, 0 to change, 0 to destroy.` (a network, two volumes, three images, three containers).
4. **Back up the state and apply:**
   ```bash
   infra/terraform/backup-state.sh ~/.local/state/lm-ops/terraform/platform.tfstate
   terraform -chdir=infra/terraform/platform apply monitoring.tfplan
   ```
5. **Check:**
   ```bash
   docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
   ```
   `lmops-prometheus` (127.0.0.1:19090), `lmops-blackbox` and `lmops-grafana` (127.0.0.1:13001) are `Up ... (healthy)`.
6. **Look:** http://localhost:19090/targets lists every target; `staging-backend` is UP once staging runs a backend with `METRICS_PORT` (the deploy of this merge). http://localhost:13001: sign in as `admin`, then Dashboards > Loan Manager > Staging.

If the backend was deployed before step 1, `staging-backend` stays DOWN (and `StagingBackendDown` fires after 2 minutes). Restart the containers server, then redeploy the same commit from the console with an approval (`plan_deploy`, `request_approval`, `deploy_application`, as in [`containers.md`](containers.md)).

## Demo (screenshot 2 for item 11a): the dashboard, and an alert that fires

1. Open the Staging dashboard: every check UP, traffic from the probes, response times.
2. Stop the backend, as `lmops`:
   ```bash
   docker stop lmops-staging-backend
   ```
3. Within a minute the dashboard shows Backend and Ready DOWN. After 2 more minutes, http://localhost:19090/alerts shows `StagingBackendDown` and `StagingNotReady` **firing** (pending first), and the dashboard's "Firing alerts" turns red. That's the screenshot: the dashboard and the alerts page.
4. Start it again; the alerts resolve at the next evaluations:
   ```bash
   docker start lmops-staging-backend
   ```

## Day to day

- **A new alert rule or dashboard:** a pull request. CI checks the configuration with promtool, runs the rule tests and the blackbox config check (`infra/monitoring/check.sh`), and rehearses the stack. After merging, pull, plan and apply as above: each container whose files changed is replaced, and its data stays. A dashboard change shows in Grafana within 30 seconds of the pull.
- **Image updates:** pin the new digest in `infra/terraform/platform/variables.tf`; the plan replaces that container, data stays.
- **Querying:** http://localhost:19090/graph, or Grafana's Explore.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| Plan: `Create Grafana's admin password first` | Step 2 |
| `staging-backend` DOWN, `connection refused` | The backend runs without `METRICS_PORT`: restart the containers server and redeploy |
| `staging-backend` DOWN, `no such host` | No backend container is running (`docker ps -a`) |
| The probes fail but the backend is UP | `/ready` can't reach the database (`docker ps`: `lmops-staging-db`), or the frontend isn't running |
| Grafana: invalid username or password | The password file changed after Grafana's first start: reset from it (the command under step 2) |
| Grafana: "Dashboard not found" | `docker logs lmops-grafana` shows provisioning errors; the JSON file may not parse |

## How this maps to the lesson

| Lesson topic | Here |
|---|---|
| Metrics collection | The API's request counter and latency histogram, labelled by route template; the process's own metrics |
| Health checks | Black-box probes of `/ready` and the login page, alongside Prometheus's own `up` |
| Alerting rules | Six staging rules with `for` durations and severities, each unit-tested in CI; four name the runbook to follow (item 13) |
| Dashboards | A provisioned Staging dashboard, versioned in the repository |
| Monitoring as code | Prometheus, Grafana and their configuration in Terraform and Git, rehearsed on every pull request |

## Limits

- **One laptop:** when it sleeps, Prometheus stops too, so it can't report its own outage. The external heartbeat does (item 12b, [`monitoring-agent.md`](monitoring-agent.md)).
- **Notifications:** the monitoring server sends them through ntfy and opens incidents (item 12a, [`monitoring-server.md`](monitoring-server.md)); the monitoring agent decides when, every 5 minutes (item 12b, [`monitoring-agent.md`](monitoring-agent.md)).
- **Local metrics only:** 30 days, no remote storage or high availability.
