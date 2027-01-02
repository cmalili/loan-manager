# Access control, audit trail and redaction (build item 4)

Item 3 checked *who* is calling: an identity key, or HTTP 401. Item 4 decides *what* each identity may do, records every decision, and keeps secrets out of what agents and logs see. Lesson: **Security and Access Control in MCP**. The table at the end maps each idea in the lesson to the code.

## How a request is checked

1. **Key → identity.** The client sends its key as a bearer token. The server hashes it and looks the hash up in `identities.json` (outside Git, under `lmops`). Unknown or expired key: HTTP 401, and an `authentication_rejected` audit line.
2. **Identity → role.** `ops/policy.yaml` (in Git) gives each identity one role.
3. **Role → grants.** A role lists, per server, the tools, resources and prompts it may use, plus everything from the roles it inherits. Anything not granted is refused (deny by default).
4. **Lists are filtered.** `tools/list`, `resources/list` and `prompts/list` show only what the role may use, so an agent never even sees the other tools.
5. **Calls are checked.** A tool call outside the grants comes back as a `PERMISSION_DENIED` error and the tool never runs. Every call, allowed or refused, gets one audit line with the identity, role and policy version.

```mermaid
flowchart LR
    REQ["request + key"] --> KEY{"key in<br/>identities.json?"}
    KEY -->|no or expired| R401["HTTP 401<br/>audit: authentication_rejected"]
    KEY -->|yes| ROLE["identity -> role<br/>ops/policy.yaml"]
    ROLE --> GRANT{"granted?<br/>conditions met?"}
    GRANT -->|no| DENY["PERMISSION_DENIED<br/>audit: refused"]
    GRANT -->|yes| TOOL["tool runs<br/>audit: ok or error"]
```

## The policy for `cicd`

"Read" in the design's access matrix is now one grant per tool, so each agent gets only what its job needs:

| Identity | Role | `get_pipeline_status` | `get_run_logs` | `list_artifacts` | `analyze_failure` | Write tools (items 5 and 8) | Prompt `triage-pipeline-failure` |
|---|---|---|---|---|---|---|---|
| `operator-console` | operator | yes | yes | yes | yes | `request_approval`, `log_audit_event`; `trigger_pipeline`, `rerun_failed_jobs`, `cancel_pipeline` each with an approval | yes |
| `monitoring-agent-staging` | monitor | yes | yes | yes | yes | `log_audit_event` | no |
| `deployment-agent-staging` | deployer | yes | no | yes | no | `trigger_pipeline`, `request_approval`, `log_audit_event` | no |
| `incident-agent-staging` | incident | yes | yes | no | yes | `rerun_failed_jobs`, `cancel_pipeline`, `escalate_failure`, `log_audit_event` | yes |
| `pr-review-agent` | reviewer | yes | yes | no | yes | none | no |
| `event-poller` | poller | no | no | no | no | none (it reads `list_workflow_runs` only, item 7) | no |
| `metrics-exporter` | exporter | no | no | no | no | none (it reads `get_ci_metrics` only, item 11b; and `get_repo_health` on git, item 14b) | no |

The read tools `assess_change_risk` and `check_approval` (item 8) go to the deployer by name and to the monitor and the operator through `@read`; `list_approvals` (item 12b) goes to the monitor and the operator through `@read` only. So does `get_ci_metrics` (item 11b, [`pipeline-metrics.md`](pipeline-metrics.md)) to the monitor and the operator; the metrics exporter gets it by name.

On `git` (item 6): `pr-review-agent` gets the five read tools plus `post_review_comment` and `flag_pr`; the monitor, the incident agent and the operator get the read tools (`@read`). Details in [`pr-review.md`](pr-review.md). `event-poller` gets `list_pull_requests` only (item 7, [`events.md`](events.md)).

Item 14a ([`git-operations.md`](git-operations.md)) adds the Git operations. The deployer gets `create_branch`, `commit_files`, `open_pr`, `merge_pr` (plain: the server asks for an approval when the risk score reaches 3), `create_release_tag`, the reads it needs, and `delete_branches` with `approval: required`. The operator gets `merge_pr` and `delete_branches`, both with `approval: required`, so even a low-risk merge from the console waits for Christopher. The PR review agent gets `check_conflicts`. The deployer's budget goes from 6 to 12 writes an hour.

Item 14b ([`repo-health.md`](repo-health.md)) adds the read tool `get_repo_health`: the monitor, the incident agent and the operator get it through `@read`, and the metrics exporter by name (its only git tool). The deployer's weekly cleanup and release tags use the grants it already has.

On `containers` (item 10a, [`containers.md`](containers.md)):

| Identity | Status, health, deployments | `get_service_logs` | `plan_deploy` | `deploy_application` | `rollback_application` | `backup_database` |
|---|---|---|---|---|---|---|
| `operator-console` | yes | yes | yes | with an approval | with an approval | no |
| `monitoring-agent-staging` | yes | yes | yes | no | no | no |
| `deployment-agent-staging` | yes | no | yes | yes; the server asks for an approval when the plan needs one | with an approval | yes |
| `incident-agent-staging` | yes | yes | no | no | no | no |
| `pr-review-agent`, `event-poller`, `metrics-exporter` | no | no | no | no | no | no |

The deployer's `deploy_application` grant is plain: the server decides per commit whether Christopher must approve (first deploy, not on `master`, risk at the threshold, unrelated history). A call whose plan has blockers is refused before any approval is used.

Item 13a adds the incident-only grants ([`incident-powers.md`](incident-powers.md)): `incident-agent-staging` holds `restart_service` and `request_rollback` with `when: [incident_open]`, and nobody else holds them. The containers server works the condition out with GitHub (an open incident the monitoring server opened); without one, the call is refused with `PERMISSION_DENIED … condition not met: incident_open`, audited as refused. Inside the tool, the server checks the named incident again. The runbooks (`containers://runbooks/*`, prompts `runbook-*`) go to the incident agent and to every role built on `observer`.

On `monitoring` (item 12a, [`monitoring-server.md`](monitoring-server.md)):

| Identity | `check_alert_status`, `query_pipeline_metrics`, `get_delivery_metrics`, `get_incidents`, `get_notifications`, `get_security_alerts` (item 12b) | `send_alert` | `create_incident` | `update_incident` | `resolve_incident` |
|---|---|---|---|---|---|
| `operator-console` | yes | no | no | no | no |
| `monitoring-agent-staging` | yes | yes | yes; the server opens one only for alerts Prometheus reports firing, critical or high | yes | no |
| `incident-agent-staging` | yes | no | no | yes | yes; the server closes it only once none of its alerts is active |
| `deployment-agent-staging` | `get_incidents` only (item 13b) | no | no | yes, for the rollbacks incidents ask for (item 13b) | no |
| everyone else | no | no | no | no | no |

Item 13b gives the deployer `get_incidents` and `update_incident`: before a rollback an incident asked for, it checks that the incident is still open, and it writes the approval request and the outcome to the incident's timeline, which wakes the incident agent ([`staging-incidents.md`](staging-incidents.md#rollbacks)). Its writes there count against its budget (20 an hour since item 15a).

On `iac` (item 15a, [`iac-server.md`](iac-server.md)): `check_drift`, `get_plan_status` and `get_state_summary` go by name to the monitor, the incident agent, the deployer and the operator; `plan_changes` and `apply_changes` (`approval: required`) to the deployer and the operator; nothing to the others. The server also refuses `apply_changes` without an approval if a grant ever forgets to ask for one.

The monitor and the operator both build on `observer`, which holds every read grant (`@read` on each server, the docs and rules, the `triage-alerts` prompt). The operator used to inherit the monitor; it doesn't anymore, because inheritance passes on writes too and a plain grant wins over `approval: required`, so the console would have gained `send_alert` and `create_incident` (design D60). Its `log_audit_event`, which came from the monitor, is now its own grant.

All roles inherit `ci-reader` (pipeline status, workflow definitions, release docs). The monitor and the operator get every read-only tool through the `@read` tag, which matches the tools the server marks read-only; write tools can never be granted that way, only by name.

**Contextual rules.** A grant can require conditions, for example `{name: rerun_failed_jobs, when: [freeze_off]}`. Conditions come from a fixed list (`freeze_off`, `master_green`, `incident_open`), so a typo fails when the policy loads. A condition that is false, has no provider yet, or can't be checked denies (fail closed). `cicd` provides `master_green`, and both servers provide `freeze_off` (item 7). The freeze switch needs no condition, though: it refuses every write on every server (below). `master_green` gets its first use in item 10, `incident_open` in item 13.

**Approvals (item 8).** A tool grant can say `approval: required`, as in `{name: trigger_pipeline, approval: required}`. The call then runs only with Christopher's approval for its exact target, checked with GitHub by the server and used once; otherwise it's refused with `APPROVAL_REQUIRED` (audit: `outcome: refused`). Only tool grants can carry it, never `@read`, and a plain grant for the same tool wins. The top-level `approvals` section sets the risk threshold, how long an approval lasts, who may approve and the GitHub environment. Details in [`approvals.md`](approvals.md).

**Write budgets and the freeze switch (item 7).** Before any write runs, the server checks two things in the ops store, whatever the grants say: the freeze switch (on: every write is refused with `FROZEN`), then the hourly budgets in `ops/policy.yaml`. Each role's `limits: {writes_per_hour: N}` caps its identities, and the top-level `limits` caps all identities together (50). A role without a limit may not write at all, and limits aren't inherited. A write over budget is refused with `BUDGET_EXHAUSTED` and the seconds until one fits. If the store can't be reached, writes are refused and reads go on (fail closed). Refused writes never run and aren't counted. In the audit log a freeze refusal is `outcome: refused` with `error_code: FROZEN`; unlike a policy refusal, it doesn't count toward a security alert. Details in [`events.md`](events.md).

**Calls a minute (item 16b).** Before the grants are even looked at, every tool call, resource read and prompt takes a token from the caller's bucket: 60 a minute per identity and server (`calls_per_minute` under `limits`). Over that, the answer is `RATE_LIMITED` with the seconds to wait, and nothing ran. Guide: [`performance.md`](performance.md#the-call-limit).

**Changing the policy.** Edit `ops/policy.yaml` in a pull request. A running server notices the change within a second and applies it, no restart needed. A change that doesn't parse or validate is rejected, the last good version stays in force, and the rejection is written to the audit log. To roll back, revert the commit. Every audit line carries `policy_version` (the first 12 characters of the file's SHA-256), so you can tell which rules decided each call.

## Keys

- One key per identity, stored only by the client (agents: `~lmops/.config/lm-ops/keys/`, mode 600; the console: your own `~/.config/lm-ops/`). Servers store the SHA-256 only.
- Keys expire after 90 days by default (`not_after`). The server logs a warning at startup for keys that expire within 14 days or have no expiry date.
- An identity can hold two keys at once, which is how rotation works without downtime:
  1. `keys.py new --identity NAME --out NEW_KEY_FILE --register IDENTITIES_FILE` (or `register` with the new key's hash),
  2. point the client at the new key file,
  3. `keys.py remove --identity NAME --sha256 OLD_HASH_PREFIX`.
- The servers reload `identities.json` too, so adding or removing a key needs no restart. They refuse an identities or policy file that another user could write (anyone who can edit them can grant themselves access). Write access for your own private group, which Ubuntu and Pop!_OS give every user and which git checkouts get by default, is fine as long as nobody else is in that group.

## Audit trail

Each line has: `ts`, `server`, `correlation_id`, `identity`, `role`, `policy_version`, `source` (client address), `method`, `target`, `arguments`, `outcome` (`ok`, `error` or `refused`), `error_code` and `duration_ms`. Other events: `server_started`, `authentication_rejected` (with the reason), `policy_reloaded`, `policy_reload_rejected`, `identities_reloaded`, `security_alert`.

- **Masking.** Argument values whose names look secret (`token`, `password`, `key`, ...) are stored as `***`; other text is redacted (below) and cut at 200 characters.
- **Rotation and retention.** The current file is `~/.local/state/lm-ops/audit/cicd.jsonl`. On the first write of a new day, the previous day's file becomes `cicd-YYYY-MM-DD.jsonl.gz`. Archives older than 90 days (`LM_OPS_AUDIT_RETENTION_DAYS`) are deleted.
- **Alerts.** Five refusals for one identity, or five rejected keys, within five minutes write a `security_alert` line and a warning in the server log: a confused or manipulated agent, or someone guessing keys. Item 12 turns these into notifications.
- Lines are written synchronously: at this volume a line costs well under a millisecond, and a security event must not wait in a buffer a crash could lose.

## Redaction

`ops/common/redact.py` replaces GitHub tokens, lm-ops keys, cloud access keys, JWTs, bearer tokens, passwords in URLs, `PASSWORD=`/`SECRET=`/`TOKEN=`-style assignments, private keys and email addresses. It runs on everything `get_run_logs` returns (each job reports how many `redactions` it made) and on audit arguments. GitHub already masks the repository's own secrets in logs (`***`); this catches what GitHub doesn't know about. It's a second layer, not a guarantee, which is why staging holds fake data only.

## Set it up on the laptop

After merging PRs #4 and #5. Server side, in an `lmops` shell:

```bash
cd ~/loan-manager && git pull --ff-only
~/.local/share/lm-ops/venv/bin/pip install --require-hashes -r ops/requirements.txt   # adds PyYAML

# Your existing console key, registered in the new format (no role field; expires in 90 days):
python3 ops/common/keys.py register --identities-file ~/.config/lm-ops/identities.json \
  --identity operator-console --sha256 184583d6d199947e590bfd1e2987aa33a4506bf32d2f8de1ba461b68f78ac7c7

# The incident agent's key (its agent arrives in item 5):
python3 ops/common/keys.py new --identity incident-agent-staging \
  --out ~/.config/lm-ops/keys/incident-agent-staging.key --register ~/.config/lm-ops/identities.json
python3 ops/common/keys.py list --identities-file ~/.config/lm-ops/identities.json
```

Restart the server once for the new code: Ctrl+C in its terminal, then step 5 of the [cicd guide](cicd-server.md). The first lines show the policy version and any key warnings.

### Try it (screenshot for item 4)

In a second `lmops` shell (`sudo machinectl shell lmops@` again), from `~/loan-manager`:

```bash
PY=~/.local/share/lm-ops/venv/bin/python
KEY=~/.config/lm-ops/keys/incident-agent-staging.key
$PY -m ops.console.call --key-file $KEY tools                                        # two tools only
$PY -m ops.console.call --key-file $KEY call list_artifacts '{"run_id": 49122386754}' # PERMISSION_DENIED
tail -n 1 ~/.local/state/lm-ops/audit/cicd.jsonl                                     # outcome "refused"
```

Then watch a policy change apply without a restart. In `ops/policy.yaml`, change the incident role's `tools: [get_run_logs]` to `tools: [get_run_logs, list_artifacts]`, save, run the `list_artifacts` call again (now allowed, with a new `policy_version` in the audit line), and put the file back with `git checkout ops/policy.yaml`.

## How the lesson shows up

| Lesson idea | Here |
|---|---|
| API key authentication, with secure storage and rotation | Random 256-bit keys, hashed on the server, mode-600 key files, 90-day expiry, two keys per identity during rotation (`keys.py`) |
| OAuth 2.0 and mTLS | Not used, by choice: one machine, servers on 127.0.0.1 only. The lesson's own test (is the security gain worth the operational overhead?) says API keys fit here. |
| Role definition | One role per agent function, named after the design's agents |
| Resource-level permissions, tagging and metadata | Grants per tool, resource pattern and prompt; `@read` uses the server's read-only annotations |
| Contextual authorization | `when:` conditions, fail closed; first live uses with the write tools (items 5, 7, 10, 13) |
| Policy management, versioning, rollback | One `policy.yaml` in Git, reloaded live, last good version kept, version in every audit line, rollback by `git revert` |
| Permission inheritance | `inherits:` (all roles build on `ci-reader`; the monitor and the operator build on `observer`) |
| Structured logging and event correlation | Same JSON fields on every server; correlation ID from the client; source address |
| Performance of logging | Synchronous on purpose at this volume (see above) |
| Retention and archival | Daily gzip archives, 90-day retention |
| Privacy and sensitive data | Masking by parameter name, redaction by content |
| Real-time monitoring | Refusal and rejected-key bursts become `security_alert` lines, which the monitoring agent pushes to Christopher's phone (item 12b) |

## Limits

- Only `cicd` exists so far; each new server uses the same `ops/common` access and audit code.
- Audit logs are local files. Forwarding them to a central system (the lesson's SIEM) is out of scope; the monitoring agent reads their security alerts and notifies (item 12b, [`monitoring-agent.md`](monitoring-agent.md)).
- Redaction can miss a secret in a format it doesn't know.
