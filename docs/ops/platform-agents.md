# Drift alerts and platform applies by the agents (item 15b)

Item 15a gave the ops layer an `iac` server that plans, applies and compares ([`iac-server.md`](iac-server.md)). Now two agents use it every hour, without being asked:

- the **monitoring agent** tells you when the rules that hold the agents in were changed in GitHub, or when something on the platform was changed that no plan can undo;
- the **deployment agent** proposes what Terraform should change on the platform, and applies it once you approve.

Lesson: Infrastructure as Code with MCP Integration (drift detection and remediation, with a person deciding). Design: [section 4.6](design.md#46-iac-configuration-management), decisions D94 to D97.

## The drift watch

Event `check_drift`, every hour: `python -m ops.agents.monitoring ... --drift`.

| What differs | What you get |
|---|---|
| A setting of the `master gate` ruleset or the `staging-approval` environment in GitHub | A push at once: `Security: GitHub's protection rules were changed`, with each setting, what it is and what it should be, and a link to the settings page. One more when it's back |
| Nothing visible, but the ruleset was edited | A push: `Security: GitHub's merge gate was edited`. GitHub doesn't show the agents who may bypass the ruleset, so an edit is all they can report: look at the bypass list |
| A container attached to another network by hand | A push with the `docker network` command that undoes it. Terraform can't (D92) |
| Anything else on the platform | No push: the deployment agent asks for an approval, and that reaches your phone. The daily digest has a line |
| The comparison failed | The event log says `failed:` with the reason, and the digest says `unknown`. It never counts as in sync |

Each difference is pushed once, and again after a week if it's still there. The agent keeps no state: the monitoring server's record of what was sent tells it what you know (D97).

## Platform applies

Event `plan_platform`, every hour: `python -m ops.agents.deployment ... --platform`.

1. It asks `check_drift` whether a plan would change anything: a setting changed by hand, a stopped or missing container, or a newer configuration on `master`.
2. If so, it saves a plan and asks for the approval, saying why: `Undo what was changed by hand: ...` or `Apply the configuration on master: ...`. The approval page shows the plan itself.
3. You approve. The `approval_decided` event starts it again with `--platform --request-id apr-...`, and it applies exactly that plan and follows it to the end.
4. A failed apply raises `PlatformApplyFailed` (high) and a hand-over line in the audit log.

**It asks once** (D95). Before planning, it looks at what became of the last plan for the very same change:

| Then | Now |
|---|---|
| Waiting for you | Nothing |
| You said no | Nothing, until the change itself is a different one (or 30 days) |
| You approved, but the event never arrived | It applies the plan |
| The request expired | It asks again |
| Applied, and it worked | Someone changed it again: it asks again |
| Applied, and the change is still there | `blocked`: Terraform can't make this change, so it needs you |
| The apply failed | `blocked` for a day, then it asks again |

Requests from your console stay yours: the agent never uses them.

After you merge a change to `infra/terraform/platform` or `infra/monitoring`, pull it in `lmops`'s checkout. Until then the agent says `blocked: master has newer platform files`.

There's no model in this (D96): every apply waits for you anyway, and the page shows you the plan.

## Set it up

As `lmops` (`sudo machinectl shell lmops@`, pasted on its own, then `cd ~/loan-manager`). There are no new settings, and the store's schema stays at 8.

1. **Update:**
   ```bash
   git pull --ff-only
   ```
2. **Restart the iac server** (Ctrl+C in its tab, then):
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.iac --env-file ~/.config/lm-ops/iac.env
   ```
3. **Check both agents:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.monitoring --env-file ~/.config/lm-ops/monitoring-agent.env --check
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.deployment --env-file ~/.config/lm-ops/deployment-agent.env --check
   ```
   The first lists `Server http://127.0.0.1:18105/mcp: OK (drift).`, the second ends with `Server http://127.0.0.1:18105/mcp: OK (platform plans and approved applies).`
4. **Restart the dispatcher** (Ctrl+C in its tab, then):
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```
   Both new checks run within the first minutes, then every hour. `LM_OPS_EVENTS_DRIFT_EVERY_S` in `events.env` changes that (900 to 86400 seconds).

## Demo (screenshot 2 for item 15b)

This item's own merge changes an alert rule and a dashboard, so the agent's first run has something real to apply. For the drift alert, **Require branches to be up to date before merging** is ticked in the `master gate` rule ([how](iac-server.md#demo-screenshot-2-for-item-15a), step 8).

1. **The alert.** Soon after the dispatcher starts, it logs `check_drift ... pushed: governance changed`, and the phone shows `Security: GitHub's protection rules were changed`.
2. **The proposal.** Then `plan_platform ... asked for apr-...: plan N. Apply the configuration on master: docker_container.grafana, docker_container.prometheus`, and within 5 minutes the push `Approval needed: Apply of platform plan N waits for you`.
3. **Approve it** from the push. The page lists both containers as `replace`, because their configuration changed. Their data stays in the volumes.
4. **The apply.** Within about 3 minutes: `approval_decided ... applied plan N: Resources: 2 added, 0 changed, 2 destroyed; a new plan has nothing left to change`.
5. **Put the rule back** in GitHub, then don't wait for the next hour:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.monitoring --env-file ~/.config/lm-ops/monitoring-agent.env --drift
   ```
   `Summary: pushed: governance back ...`, and the phone shows the `Resolved:` push.
6. **The record:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env log
   ```
7. **Screenshot 2, one image:** the phone's notifications (the security push, the approval and the resolved one) beside the log lines of steps 1, 2 and 4.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `check_drift ... failed: Nothing is answering at http://127.0.0.1:18105/mcp` | The iac server isn't running |
| `blocked: master has newer platform files` | `git pull --ff-only` in `lmops`'s checkout; the next hourly run plans them |
| `blocked: uncommitted changes in ...` | Someone edited files in the checkout: `git status` there |
| `blocked: plan N was applied and the change is still there` | [`iac-server.md`](iac-server.md#troubleshooting), the healthcheck row |
| You rejected a plan and want it after all | Ask yourself, from the console or with the deployment agent's key: `plan_changes`, then `request_approval` |
| Neither event in `python -m ops.events log --all` | The dispatcher runs old code, or the agents' env files aren't set in `events.env` |

## How this maps to the lesson

| Lesson point | Where |
|---|---|
| Scheduled drift detection | `check_drift` and `plan_platform`, hourly |
| Telling drift from a pending change | `by hand` or `not applied` in the request's reason |
| Remediation with a person deciding | The agent proposes, Christopher approves the exact plan, the server applies it once |
| Protecting the rules themselves | Governance drift is pushed as a security alert; no agent can change it back |
| Avoiding alert fatigue | One push per difference, one request per change, quiet runs hidden from the log |

## Limits

- **Up to an hour's delay** between a change and its alert, more while the laptop sleeps.
- **The bypass list stays invisible** to the agents; the edit date is the only hint.
- **Pulling stays manual**, like restarting servers after a pull, until item 17.
- **A missing staging database** is found here within the hour, but the incident agent still hands it over at once (its runbook says so): it can't plan.
