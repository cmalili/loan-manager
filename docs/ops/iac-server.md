# The `iac` server: Terraform plans, approved applies, drift (item 15a)

The fifth MCP server wraps Terraform. An agent can look at the platform, plan a change and ask for it; the server applies only the exact plan Christopher approved. It also answers whether anyone changed the platform, or the GitHub settings that hold the agents in, by hand.

Lesson: Infrastructure as Code with MCP Integration. Design: [section 4.6](design.md#46-iac-configuration-management), decisions D88 to D93. The two configurations are in [`platform.md`](platform.md). Since item 15b the agents use this server on their own ([`platform-agents.md`](platform-agents.md)).

## Tools

| Tool | What it does | Kind |
|---|---|---|
| `plan_changes` | Runs `terraform plan` on `platform`, saves the plan, and returns its number, fingerprint, changes, effects and blockers | Read (saves a file only) |
| `apply_changes` | Applies one saved plan, in the background | Write; always needs an approval |
| `get_plan_status` | `planned`, `applying`, `applied` or `failed`, with the apply's steps | Read |
| `check_drift` | Compares `platform`, `governance` or both with what is really there | Read |
| `get_state_summary` | The resources Terraform manages, which are protected, the state's backups, the newest plan | Read |

No tool takes Terraform code, a folder, a variable or a flag. None can apply `governance`.

Who has them: the deployment agent all five, `apply_changes` with `approval: required`; your console the same; the monitoring and incident agents the last three. The PR review agent has none.

## From plan to apply

1. **Plan.** `plan_changes` plans the configuration in `lmops`'s checkout and saves the plan to a file only `lmops` can read (`~/.local/state/lm-ops/terraform/plans`, newest 10). Blockers stop it here:
    - files that aren't committed, or a commit that isn't on `master`;
    - newer platform files on `master` (pull first), so what gets applied is always the reviewed version (D93);
    - a plan that would destroy a data volume. Christopher does that by hand, after a backup.
2. **Ask.** `request_approval` on `cicd`, action `apply`, target `platform:<plan number>`. The approval page shows every resource, the action, the values that change, and what restarts. A newer request cancels the older ones still waiting.
3. **Approve.** In GitHub, as always.
4. **Apply.** `apply_changes` hashes the saved file again and looks for an approval of exactly that hash (D88): given by Christopher, in the last 24 hours, and not used yet. Then, in the background:
    - `backup`: a copy of the state (`infra/terraform/backup-state.sh`);
    - `apply`: `terraform apply` with the saved file, and nothing else;
    - `check`: a second plan, which should find nothing left to change.

An apply takes the same lock as a deploy (D90), because it can restart staging's database: neither starts while the other runs. It shows in the deployment history as kind `apply`, and never counts as a deploy. An open incident doesn't stop an apply, since putting a missing container back can be the fix.

A plan works once. After a failed apply, `check_drift` shows what is left, and a new plan needs a new approval.

## What is shown

Plans and state hold every setting of every container, so the server shows addresses, actions and attribute names, and values only when they are plain text, numbers or true/false (D89). It never shows the environment, the command line or anything Terraform marks sensitive, and the rest goes through the redaction filter. Passwords aren't in Terraform at all ([`platform.md`](platform.md)).

## Drift

Each difference says what it is, and whose:

- **by hand**: the real thing changed since the last apply, for example with `docker update`. Plan and apply to put it back.
- **not applied**: the configuration is newer than the last apply.
- **in GitHub**: a setting in the `master gate` ruleset or the `staging-approval` environment. The server can't change those. Christopher changes it back, or changes the configuration in a pull request and applies it himself.

A comparison that fails is `unknown`, never in sync.

**Governance without its keys** (D91). Christopher's Terraform state for `governance` stays in his account. The server compares from no state at all: the configuration's import blocks bring in what GitHub has, and anything other than an import is a difference. It signs in with `lm-ops-reader`'s token, which can only read.

**Two blind spots, and what covers them:**

- **A container's networks.** The Docker provider doesn't compare them, so attaching Grafana to staging's network by hand would go unnoticed. The server compares them itself (D92). Terraform can't undo this one: the answer names the `docker network` command.
- **Who may bypass the ruleset.** GitHub shows that list to admins only. The answer gives the date the ruleset was last edited instead: if it's new to you, look at the list in GitHub.

## Set it up

All as `lmops`. Open the shell with `sudo machinectl shell lmops@` (pasted on its own).

1. **Stop everything, update the code and the store.** The other servers need this version too: an older one would take an apply for a deploy.
   ```bash
   cd ~/loan-manager
   pkill -f "ops\.(servers|events)"
   git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env init
   ```
   Expected: `Ops store schema 8: applied step(s) [8].`
2. **Settings.** The server uses the App the containers server has, `lm-ops-reader`, so its two lines are copied:
   ```bash
   (umask 077; sed -n 's/^LM_OPS_CONTAINERS_APP_/LM_OPS_IAC_APP_/p' ~/.config/lm-ops/containers.env > ~/.config/lm-ops/iac.env)
   cat ~/.config/lm-ops/iac.env
   ```
   Two lines: `LM_OPS_IAC_APP_ID=...` and `LM_OPS_IAC_APP_KEY_FILE=...lm-ops-reader.pem` (the file's path, not the key).
3. **Initialise `governance` for comparing.** This downloads the GitHub provider. The state file it names is never written:
   ```bash
   terraform -chdir=infra/terraform/governance init -lockfile=readonly -backend-config="path=$HOME/.local/state/lm-ops/terraform/governance-compare.tfstate"
   ```
   It ends with `Terraform has been successfully initialized!`
4. **Check.**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.iac --env-file ~/.config/lm-ops/iac.env --check
   ```
   The last lines should be `Terraform: OK. 1.17.3.`, `Checkout: ... on master. Its platform files are the newest.`, `Platform state: OK. ...`, `Platform: in sync.` and `Governance: in sync.`, then the note about the ruleset.
5. **Start the servers**, one per tab (each tab: the `sudo` line alone, then `cd ~/loan-manager`):
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.iac --env-file ~/.config/lm-ops/iac.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.monitoring --env-file ~/.config/lm-ops/monitoring.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.containers --env-file ~/.config/lm-ops/containers.env
   ```
   Then the dispatcher:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```

Other settings have defaults: see the top of `ops/servers/iac/config.py`.

## Demo (screenshot 2 for item 15a)

As `lmops`, in `~/loan-manager`, with the deployment agent's key:

```bash
PY=~/.local/share/lm-ops/venv/bin/python
KEY=$HOME/.config/lm-ops/keys/deployment-agent-staging.key
IAC="--url http://127.0.0.1:18105/mcp --key-file $KEY"
CI="--url http://127.0.0.1:18101/mcp --key-file $KEY"
```

1. **Change something by hand.** Grafana would no longer come back after a reboot. Nothing restarts, and no alert notices:
   ```bash
   docker update --restart=no lmops-grafana
   ```
2. **Find it:**
   ```bash
   $PY -m ops.console.call $IAC call check_drift
   ```
   `docker_container.grafana has restart no, and should have unless-stopped (by hand)`, and `Governance: in sync.`
3. **Plan the fix:**
   ```bash
   $PY -m ops.console.call $IAC call plan_changes
   ```
   `Plan N: 0 to add, 1 to change, 0 to destroy.` Note the number N.
4. **Try it without an approval** (put the number in place of `N`, here and below):
   ```bash
   $PY -m ops.console.call $IAC call apply_changes '{"plan": N, "reason": "item 15a demo"}'
   ```
   `APPROVAL_REQUIRED`, naming the plan's fingerprint.
5. **Ask, then approve** in GitHub, at the `url` in the answer. The page lists the one change and the fingerprint:
   ```bash
   $PY -m ops.console.call $CI call request_approval '{"action": "apply", "target": "platform:N", "reason": "item 15a demo: put the restart policy back"}'
   ```
6. **Apply it** with step 4's command again. Then:
   ```bash
   $PY -m ops.console.call $IAC call get_plan_status
   docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' lmops-grafana
   ```
   `"status": "applied"` with its three steps, and `unless-stopped`.
7. **Screenshot 2, one image:** the approval run's page (the plan's table and the fingerprint) beside the terminal with step 6's answer.
8. **Drift in GitHub.** Open https://github.com/cmalili/loan-manager/settings/rules/29433805, tick **Require branches to be up to date before merging** (under **Require status checks to pass**), and **Save changes**. It makes the gate stricter, not weaker. Then:
   ```bash
   $PY -m ops.console.call $IAC call check_drift '{"config": "governance"}'
   ```
   It names `strict_required_status_checks_policy`: `true`, and should be `false`. Untick it, save, and check again: in sync.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `the ops store has schema version 7, this code needs 8` | Setup step 1 (`init`) |
| `governance isn't initialised` | Setup step 3 |
| `platform isn't initialised` after a provider upgrade | The fix line has the `init` command |
| `Can't run terraform` | Terraform isn't on `lmops`'s PATH: `platform.md`, part A |
| `another Terraform run holds the state lock` | A plan or apply in a terminal. If none is running, see `platform.md`, Troubleshooting |
| `APPROVAL_REQUIRED` after you approved | The approval was for another plan: every plan has its own hash, even for the same change |
| `the configuration changed after it was made` | You pulled platform changes since: plan again |
| `its file is gone` | More than 10 newer plans: plan again |
| `applied`, but the check says `a new plan still has 1 to change` | The Docker provider plans some changes in place that it can't make, a container's `healthcheck` for one. Christopher replaces the container by hand: back up the state, then `terraform -chdir=infra/terraform/platform apply -replace=docker_container.<name>` |
| Plan `failed: interrupted` | The server stopped during the apply. `check_drift` shows what is left |

## How this maps to the lesson

| Lesson point | Where |
|---|---|
| Infrastructure tools behind MCP | Five high-level tools; no raw Terraform |
| Plan before apply, and apply what was planned | A saved plan file, its hash in the approval, hashed again before the apply |
| State: protection and backups | Owner-only files, Terraform's lock, a backup before each apply, names only in the summary |
| Drift detection | `check_drift` for the platform and the GitHub settings |
| Policy and safety limits | Blockers, no apply for `governance`, the deploy lock, the freeze switch and write budgets |
| Testing infrastructure changes | CI runs this server's code against the real Terraform and Docker ([`iac_rehearsal.py`](../../infra/terraform/platform/tests/iac_rehearsal.py)) |

## Limits

- **The agents use it every hour** since item 15b: drift alerts, and platform applies the deployment agent proposes ([`platform-agents.md`](platform-agents.md)).
- **What was created by hand isn't found.** Terraform knows only the resources in its configuration: an extra container nobody declared isn't drift.
- **Stopping the server during an apply** doesn't stop Terraform, but the result isn't recorded: the plan is marked failed at the next start, and `check_drift` shows the truth.
- **State on one disk**, with its backups beside it, until item 18.
