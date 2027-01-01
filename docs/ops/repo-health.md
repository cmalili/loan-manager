# Release tags, branch cleanup and repository health (item 14b)

The agents now do their own Git work with item 14a's tools. The deployment agent tags every commit it deploys successfully. Once a week it also asks you to approve deleting the branches that are done, as one exact list, and deletes exactly that list when you approve. The repository's health goes to Prometheus, a Grafana dashboard and two alert rules, and the monitoring agent's daily digest gets a line about it.

Lesson: Automated Git Operations via MCP. Design: [`design.md`](design.md), sections 4.3 and 8, decisions D83 to D87. The tools themselves are in [`git-operations.md`](git-operations.md).

## What each agent does

| Who | When | What |
|---|---|---|
| Deployment agent | Right after a deploy it started succeeds | `create_release_tag` on the deployed commit: `staging-YYYY.MM.DD.N` (D83). If the tag can't be made, the report gets a note and the run still passes, because the deploy itself happened. Rollbacks and the console's deploys aren't tagged |
| Deployment agent | Once a week (event `clean_branches`) | Proposes the merged branches and finished `test/` demos as one cleanup approval, and deletes them once you approve (D84, below) |
| Monitoring agent | Every 5 minutes, and in the daily digest | Pushes the cleanup approval like any other approval (item 12b). The digest adds one line from `get_repo_health`: open pull requests (flagged ones, conflicts), branches that can go, quiet branches with unmerged work by name, and the newest release (D87) |
| Metrics exporter | Every 5 minutes | Writes `repo.prom` from `get_repo_health` (D86) |

## The weekly cleanup

1. The dispatcher queues `clean_branches` once a week (`LM_OPS_EVENTS_CLEANUP_EVERY_S`, default 604800 s). It checks the ops store first, so a restart doesn't queue the same week twice. The first start of the dispatcher in a week runs the cleanup straight away.
2. The deployment agent (`--cleanup`) calls `list_stale_branches` and proposes:
    - merged branches, whose work is on `master`;
    - `test/` demos whose pull request is closed or that had no commit for a week.

   It never proposes quiet branches with unmerged work, because deleting someone's work is your call; the digest names them instead. Names matching `LM_OPS_CLEANUP_KEEP` (comma-separated patterns with `*` and `?`, in `deployment-agent.env`) are left out too. At most 50 go in one list.
3. It asks with `request_approval` (action `cleanup`, target `branches:<n>`, the names). The cicd server keeps the names with the request (ops store schema 7). The approval page lists each branch and the commit it points at, and the monitoring agent pushes it to your phone.
4. When you approve, the approval run's `approval_decided` event starts `--cleanup --request-id apr-...`. The agent reads the request back with `check_approval`, which now returns its branches. It acts only if it asked itself, and if the approval is approved and unused. Then it calls `delete_branches` with exactly those names.
5. The git server checks every branch's commit against the approved fingerprint before deleting anything (D80). If a branch moved, got a pull request or went away in the meantime, nothing is deleted. The run ends without an error, and next week's list starts fresh.

Other cases:

- **A request already open for the same list:** asking again returns it, so no second approval is made.
- **You rejected the list:** that "no" stands for the same list. It is asked again only when the list changes.
- **The approval event never arrived** (the dispatcher was off): the next weekly run finds the approved request and finishes the deletion.
- **The console's own cleanups** (14a's manual steps): the agent leaves those to you.

## Repository health

`get_repo_health` on the git server is a read tool, so the monitoring agent, the incident agent and the console get it through `@read`, and the exporter has it by name. It returns:

| Part | What |
|---|---|
| Open pull requests | Count, drafts, flagged (`ai-flagged`), conflicting, and the age of the oldest. Each of the 20 oldest is also listed: number, title (the author's text, so data only), author, age, draft, flagged, and conflicts from GitHub's test merge (not checked for drafts) |
| Merges | Merged in the last 7 days and in the 7 before. Merged in 30 days, with the median and 90th percentile time from opening to merge |
| `master` | Commits in the last 7 days |
| Branches | Total, and stale by kind: merged, demo, quiet with unmerged work (the quiet ones by name) |
| Releases | How many `staging-` tags there are, the newest and when it was made, and how many commits on `master` came after it |

Annotated tags never change, so the server remembers each tag's commit after the first look.

### In Prometheus (`repo.prom`)

| Series | Labels |
|---|---|
| `lmops_repo_open_pull_requests` | `state`: ready, draft |
| `lmops_repo_flagged_pull_requests`, `lmops_repo_conflicting_pull_requests` | |
| `lmops_repo_oldest_open_pull_request_age_seconds` | only while one is open |
| `lmops_repo_merged_pull_requests` | `window`: 7d, prev_7d, 30d |
| `lmops_repo_time_to_merge_seconds` | `quantile`: 0.5, 0.9; `window`: 30d |
| `lmops_repo_master_commits` | `window`: 7d |
| `lmops_repo_branches`, `lmops_repo_stale_branches` | `kind`: merged, demo, quiet |
| `lmops_repo_release_tags`, `lmops_repo_last_release_timestamp_seconds`, `lmops_repo_commits_since_release` | |

If the git server doesn't answer, `repo.prom` keeps its old contents. After 15 minutes that raises OpsMetricsStale, as with the CI file.

### The dashboard and the alerts

Grafana's **Repository** dashboard is at http://localhost:13001/d/lm-ops-repo. Its rows: pull requests, merges, branches and releases, then pull requests and branches over time.

| Alert | When | Severity |
|---|---|---|
| FlaggedPullRequestOpen | An open pull request has had `ai-flagged` for 30 minutes | medium: goes to the daily digest |
| UnreleasedCommits | `master` has had commits after the newest release tag for a day, so deploys are being held back (an approval waiting, an open incident, a red `master`) | low: dashboard only |

Rules: `infra/monitoring/prometheus/rules/repo.yml`, tested in `tests/repo_test.yml`.

## Set it up

Do this after merging, as `lmops`. Open the shell with `sudo machinectl shell lmops@` (pasted on its own), then `cd ~/loan-manager`.

1. **Code and store:**
   ```bash
   git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env init
   ```
   Expected: `Ops store schema 7: applied step(s) ...`.
2. **Restart the cicd and git servers** (Ctrl+C in each one's terminal, then start it again). Cleanup requests then keep their names, and the git server gets `get_repo_health`.
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
   ```
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env
   ```
3. **Checks:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.deployment --env-file ~/.config/lm-ops/deployment-agent.env --check
   ~/.local/share/lm-ops/venv/bin/python -m ops.metrics.exporter --env-file ~/.config/lm-ops/metrics-exporter.env --check
   ```
   The first ends with `Server http://127.0.0.1:18102/mcp: OK (release tags and the weekly cleanup; LM_OPS_CLEANUP_KEEP keeps nothing)`. The second prints `Repo: OK.` with the summary.
4. **Prometheus and Grafana** get the new rules and dashboard:
   ```bash
   terraform -chdir=infra/terraform/platform plan -out=repo-health.tfplan
   ```
   Expected: `Plan: 2 to add, 0 to change, 2 to destroy.` That is Prometheus and Grafana replaced because their configuration changed. Their data volumes stay.
   ```bash
   infra/terraform/backup-state.sh ~/.local/state/lm-ops/terraform/platform.tfstate
   terraform -chdir=infra/terraform/platform apply repo-health.tfplan
   ```
5. **Restart the dispatcher** (Ctrl+C in its terminal, then start it again), so that it knows `clean_branches` and the cleanup approvals:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env dispatcher
   ```
   Its first step queues this week's cleanup.

## Demo (screenshot 2 for item 14b)

The merge of this item's own pull request is most of the demo: the agents do the work, and you approve.

1. **Before setup step 5**, close the finished demo pull requests in GitHub (#29, and #11 if you're done with it), so their branches can go too.
2. **The cleanup asks.** Right after the dispatcher starts, its log shows a line like `#… clean_branches timer:clean_branches:… -> deployment-agent: done (asked for apr-…: delete N merged branch(es) and finished demo(s))`. Within 5 minutes the monitoring agent pushes the approval to your phone.
3. **Approve it.** Open the approval run (the push links it), check the **Branches to delete** table, then **Review deployments**, tick **staging-approval** and **Approve and deploy**. Within about 2 minutes the dispatcher shows `approval_decided … -> deployment-agent: done (deleted N of N branch(es) Christopher approved (apr-…))`, and the branches are gone from https://github.com/cmalili/loan-manager/branches
4. **The release tag.** About 7 minutes after the merge, CI passes on `master` and the deployment agent asks you to approve the deploy. The pull request changes `ops/policy.yaml` and Terraform's rehearsal, so it counts as risky; the app code is unchanged. Approve it once setup is done. The dispatcher then shows `deployed <commit>: deployment #… succeeded; tagged staging-YYYY.MM.DD.1`, and the tag is at https://github.com/cmalili/loan-manager/tags
5. **The record:**
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env log
   ```
6. **The dashboard:** open http://localhost:13001/d/lm-ops-repo. Within 5 minutes of the deletions, **Can go** drops, and **Since the last release** counts from the tag.
7. **Screenshot 2 (one image):** the Repository dashboard beside the terminal showing the `log` lines for the cleanup request, the deletion and the tagged deploy. Zoom out with Ctrl and − until both fit.

Tomorrow's digest (after 8:00) carries the repository line.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `the ops store has schema version 6, this code needs 7` | Setup step 1 (`init`) |
| `--check`: `MISSING tools on http://127.0.0.1:18102/mcp` | The git server runs old code: setup step 2 |
| Exporter: `repo: ... repo.prom left as it was` | The git server is down or old; the dashboard shows the file's age |
| The cleanup says `... doesn't list its branches` | The request was made before schema 7 (or by old cicd code): the next weekly run asks again |
| `the branches changed since apr-... was approved` | A branch moved or got a pull request after you approved; nothing was deleted, and the next run asks again |
| No `clean_branches` in `python -m ops.events log --all` | The dispatcher runs old code, or the deployment agent's env isn't set (`LM_OPS_EVENTS_DEPLOYMENT_AGENT_ENV`) |

## How this maps to the lesson

| Lesson point | Where |
|---|---|
| Release tagging after a good deploy | The deployment agent tags each commit it deployed successfully |
| Automated stale branch cleanup | Weekly proposal, your approval of the exact list, deletion of that list only |
| Human oversight of destructive Git work | Unmerged work is never proposed; a "no" stands; a changed branch voids the approval |
| Repository health metrics | `get_repo_health`, `repo.prom`, the Repository dashboard, two alert rules, the digest line |

## Limits

- **Agents don't open or merge pull requests on their own.** Nothing in this system needs automated code changes yet. The tools from 14a are there for when something does.
- **The newest 100 closed pull requests** feed the merge counts and the merged-branch check, and only the 20 oldest open ones are test-merged for conflicts.
- **A missed tag stays missed.** If the git server is down when a deploy finishes, or the hourly write budget is used up, that commit gets no tag; the event log says `no release tag` with the reason, and the next deploy is tagged as usual.
