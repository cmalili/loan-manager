# Approval gates bound to fingerprints (item 8)

Some actions wait for Christopher. An agent or the console asks with `request_approval`; Christopher approves or rejects in GitHub; the server that will act checks that approval itself, for the exact commit or run attempt, and uses it once. No agent can approve, and nothing an agent says counts as an approval.

Lesson: Approval Workflows and Human-AI Collaboration (risk-based routing, the human-first and AI-first patterns, an audit trail of decisions). Design: [section 5.4](design.md#54-approvals), decisions D29 to D33.

```mermaid
sequenceDiagram
    participant A as Console or agent
    participant S as cicd server
    participant G as GitHub
    actor C as Christopher
    A->>S: request_approval(merge, pr:11)
    S->>G: read PR 11: head 276c206...
    S->>G: dispatch approval.yml on master
    G-->>S: run 123
    S-->>A: pending, link to run 123
    G->>C: run waits in staging-approval
    C->>G: Review deployments: approve or reject
    A->>S: the action itself
    S->>G: run 123: who started it, title, age, reviews
    S->>S: unused? mark it used
    S->>G: act once
```

## How it works

**The fingerprint.** An approval is for one action on one target at one state of it. The server works out that state from GitHub when the request is made, and again when the action runs; callers never supply it.

| Action | Target | Fingerprint |
|---|---|---|
| `merge` | `pr:11` | The pull request's head commit |
| `trigger_pipeline` | a branch | The branch's head commit |
| `rerun_failed_jobs`, `cancel_pipeline` | `run:51` | The run and its attempt (`51:2`) |
| `deploy`, `rollback` (item 10) | `commit:<sha>` | The commit |
| `cleanup` (item 14a) | `branches:<how many>`, with `branches` listing the names | A hash over each branch and the commit it points at ([`git-operations.md`](git-operations.md)); the request keeps the names, which `check_approval` returns (item 14b) |
| `apply` (item 15a) | `platform:<plan number>`, from `plan_changes` on the `iac` server | The SHA-256 of the saved plan file ([`iac-server.md`](iac-server.md)) |

A new commit, or a new run attempt, means a new fingerprint and a new approval. A new request cancels the older ones for the same target that are still waiting. Every Terraform plan is a new target, so a request for a newer plan cancels the waiting ones for older plans. Item 18 adds restores.

**The request.** `request_approval` starts `.github/workflows/approval.yml` on `master` with the GitHub App `lm-ops-cicd`. The run's title is the whole request: `Approval apr-1a2b3c4d5e6f: merge pr:11 @ 276c2068...`. Its first job writes a summary: action, target, fingerprint, who asked and why, when it expires, and for merges the risk score and its reasons. Its second job waits in the `staging-approval` environment until Christopher approves or rejects. The workflow has no permissions and approves nothing by itself. Asking again while a request is open returns it instead of starting another. A rejection stands for that commit or attempt: asking again returns it, so an agent can't wear Christopher down; a new commit (or 24 hours) allows a new request.

**The check.** Before acting, the server reads the run from GitHub and accepts it only if all of these hold:

1. It is a run of `.github/workflows/approval.yml`, from `master`, started by `workflow_dispatch`.
2. `lm-ops-cicd[bot]` started it (so no copy of the workflow, and no other account, can make a request).
3. Its title names the same action, target and fingerprint as the call.
4. It is less than 24 hours old (`approvals.expire_hours` in `ops/policy.yaml`).
5. GitHub's deployment reviews show Christopher (`approvals.approvers`) approved it in `staging-approval`, and nobody rejected it.
6. It hasn't been used.

The ops store keeps which run holds which request, and which approvals were used. It can't make an approval: only GitHub's reviews can.

**Once only.** An approval is marked used after the freeze switch and the write budget let the call through, and before it runs. A frozen or over-budget call keeps the approval for later; a replay, or a second call at the same moment, is refused. If the action then fails on GitHub's side, ask again.

**Who needs one.**

| Caller | Needs an approval for |
|---|---|
| `operator-console` (the Claude app) | Every write: `trigger_pipeline`, `rerun_failed_jobs`, `cancel_pipeline` (`approval: required` in `ops/policy.yaml`). Asking (`request_approval`) is the one write it makes freely |
| `deployment-agent-staging` | Deploys and merges scoring 3 or more (items 10 and 14a), every rollback, every branch cleanup (its weekly one too, item 14b), every Terraform apply (item 15a); starting CI doesn't |
| `incident-agent-staging` | Nothing yet: reruns stay within the retry budget, and escalations are issues |

The console runs a general model on whatever it reads, so it's the easiest to steer with a planted instruction; its writes wait for Christopher (D33). The agents' routine writes are narrow, budgeted and checked by the server.

**The risk score** (`assess_change_risk`, `ops/common/risk.py`). Each kind of change counts once:

| Change touches | Points |
|---|---|
| `backend/alembic/versions/` (schema) | 4 |
| Sign-in and permissions (`core/security.py`, `api/dependencies.py`, the auth route, service, schema and user model) | 3 |
| Anything else under `backend/app/services/`, `models/` or `schemas/` (loan, payment, fee or audit logic) | 3 |
| `.github/workflows/` or `.github/actions/` | 3 |
| `ops/policy.yaml` | 3 |
| `infra/terraform/` | 3 |
| More than 20 files or 500 changed lines | 1 |

Low is 0 to 2, medium 3 to 5, high 6 or more. Merges and deploys scoring `approvals.risk_threshold` (3) or more need an approval. Pull request #11 (a migration and a new money service) scores 7. The CI result is reported beside the score.

**The tools** (`cicd` server):

| Tool | What it does | Kind |
|---|---|---|
| `assess_change_risk` | Score and reasons for a pull request (`pr`) or a commit (`commit`), with its CI result | Read |
| `request_approval` | Asks for one action on one target; returns the request ID and the link | Write |
| `check_approval` | `pending`, `approved`, `used`, `rejected`, `expired` or `invalid`, checked with GitHub now | Read |
| `list_approvals` | The requests of the last 1 to 72 hours (24 by default, at most 20), newest first, each checked with GitHub now, with counts and who is waiting for Christopher (item 12b) | Read |
| `log_audit_event` | Records a decision (`decision`, `handoff`, `approval`, `note`) in the audit log with the call's correlation ID | Write (audit only) |

A call that needs an approval and has none is refused with `APPROVAL_REQUIRED`; the error names the target and fingerprint, and the request and its link when there is one. The audit line says `"outcome":"refused"`.

## Set it up

**1. The environment, by hand** (governance stays with you). Create it before the first request: if a workflow names an environment that doesn't exist, GitHub creates it without protection and runs the job straight away. The server would still refuse (no review, no approval), but the request would be wasted.

1. Open https://github.com/cmalili/loan-manager/settings/environments/new
2. **Name:** `staging-approval`, then **Configure environment**.
3. Tick **Required reviewers** and add `cmalili`. Leave **Prevent self-review** unticked (the bot starts the runs, not you).
4. Untick **Allow administrators to bypass configured protection rules**.
5. **Deployment branches and tags:** choose **Selected branches and tags**, then **Add deployment branch or tag rule**: type Branch, name pattern `master`, **Add rule**.
6. **Save protection rules**.

No secrets or variables go in this environment.

**2. Merge, then update** (as `lmops`: `sudo machinectl shell lmops@`, then `cd ~/loan-manager`):

```bash
git pull --ff-only
~/.local/share/lm-ops/venv/bin/python -m ops.events init
```

Expected: `Ops store schema 2: applied step(s) [2].` Until this runs, approval tools answer that the store needs `init`, and calls that need an approval are refused.

**3. Restart the servers** (`cicd`, then `git`: Ctrl+C in each terminal, then start each again as before). The `cicd` check now ends with:

```
Approvals: approval.yml is active; runs count only when lm-ops-cicd[bot] started them.
```

If the App's slug isn't `lm-ops-cicd`, set `LM_OPS_CICD_APP_SLUG` in `cicd.env`.

**4. The console.** In your own terminal: `cd ~/loan-manager && git pull --ff-only`, then quit and reopen the Claude desktop app. The `lm-ops-cicd` connector lists the four new tools, and `trigger_pipeline`, `rerun_failed_jobs` and `cancel_pipeline` (each with an approval).

## Demo (screenshot 2 for item 8)

In your own terminal (as `cmalili`), from `~/loan-manager`:

```bash
PY=~/.local/share/lm-ops/console-venv/bin/python
KEY=~/.config/lm-ops/operator-console.key
$PY -m ops.console.call --key-file $KEY call assess_change_risk '{"pr": 11}'
$PY -m ops.console.call --key-file $KEY call request_approval \
  '{"action": "merge", "target": "pr:11", "reason": "Item 8 demo: a high-risk merge waits for Christopher"}'
```

The first prints risk 7 (high): migration 4, money 3. The second prints the request ID and a link. Open the link: the run is titled with the request, the action, `pr:11` and the head commit; the summary shows the risk table and the fingerprint; the job **Waiting for Christopher** waits with **Review deployments**. That page is the screenshot.

Then reject it (pull request #11 must never be merged): **Review deployments**, tick `staging-approval`, add a comment, **Reject**. Check:

```bash
$PY -m ops.console.call --key-file $KEY call check_approval '{"request_id": "apr-..."}'
```

It says `rejected` by `cmalili`.

The same works from the desktop app: "Using lm-ops-cicd, assess the risk of PR 11 and ask Christopher to approve merging it."

**The gate, end to end (optional).** On a branch whose head has no CI run yet (ask me to push one, such as `test/approval-demo`):

1. `call trigger_pipeline '{"branch": "test/approval-demo", "reason": "item 8 gate demo"}'` is refused: `APPROVAL_REQUIRED`, none requested.
2. `call request_approval '{"action": "trigger_pipeline", "target": "test/approval-demo", "reason": "item 8 gate demo"}'`, then approve it in GitHub.
3. The same `trigger_pipeline` call now starts CI.
4. Once more: refused, `already used`.
5. As `lmops`: `tail -n 4 ~/.local/state/lm-ops/audit/cicd.jsonl` shows the refusals and the one call that ran.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `request_approval`: `approval.yml isn't on master yet` | Merge the item 8 pull request |
| `check_approval`: `invalid ... lm-ops-cicd[bot] didn't start it` | The server runs with a token instead of the App, or `LM_OPS_CICD_APP_SLUG` is wrong |
| `invalid ... ended (success) without an approval` | The environment had no required reviewer, so GitHub ran the job at once. Do step 1, then ask again |
| No **Review deployments** button | You aren't a required reviewer of `staging-approval` (step 1) |
| `the ops store has schema version 1` | Step 2 (`init`) |
| `expired` | Older than 24 hours: ask again. The old run can't be used; reject it so it stops waiting |
| `APPROVAL_REQUIRED ... already used` | Each approval allows one call: ask again |

## How this maps to the lesson

| Lesson topic (Approval Workflows and Human-AI Collaboration) | Here |
|---|---|
| Risk-based routing | `assess_change_risk`; the threshold and expiry in `ops/policy.yaml` |
| The request lifecycle | pending, then approved, rejected or expired; approved becomes used after one call |
| Human-first with AI assistance | The console investigates and asks; its writes run only with an approval |
| AI-first with human oversight | Agents' routine writes run on their own; risky ones wait (deploys and merges, items 10 and 14) |
| Approving the exact change | Fingerprints worked out by the server, checked again at the moment of acting |
| Escalation and timeouts | Expiry after 24 hours (fail closed); a push when an agent asks, and one reminder after 4 hours (item 12b) |
| Audit trail | A line for every request, use and refusal, with correlation IDs; `log_audit_event` for decisions |
| Separation of duties | Agents ask; only Christopher's review in GitHub approves; the environment is set by hand |

## Limits

- Pushes come from the monitoring agent (item 12b, [`monitoring-agent.md`](monitoring-agent.md)): one when an agent's request appears, one reminder after 4 hours, none for requests from your own console. With the agent off, `list_approvals` and the Actions tab show what's waiting.
- `trigger_pipeline` takes a branch, not a commit (GitHub's `workflow_dispatch`), so a push in the instant between the check and the dispatch would run CI on the newer commit. Merges (item 14) pass the approved SHA to GitHub, which refuses if the head moved.
- A request that expires keeps waiting in GitHub until you reject it, a newer request for the same target replaces it, or GitHub's 30-day limit. It can never be used.
- One approver. When Christopher is away, nothing that needs an approval happens.
