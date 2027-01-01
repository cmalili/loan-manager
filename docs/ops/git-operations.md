# Git operations (item 14a)

The `git` server gains the Git operations from the plan: branches, commits and pull requests that follow the [conventions](git-conventions.md), conflict checks that know about Alembic, merges with the strategy each branch type sets, cleanup of stale branches with an approval of the exact list, and release tags on commits that deployed to staging. These are the server side; item 14b has the agents use them on their own ([`repo-health.md`](repo-health.md)). Called by hand, they take the deployment agent's key.

Lesson: Automated Git Operations via MCP. Design: [`design.md`](design.md), section 4.3, decisions D78 to D82.

## The tools

| Tool | What it does | Kind |
|---|---|---|
| `create_branch` | Starts a branch from `master` (or from a commit on `master`). The name must be `feat/`, `fix/`, `docs/`, `chore/`, `hotfix/`, `release/` or `test/`, then 2 to 60 lowercase letters, digits, dots, dashes or underscores | Write |
| `commit_files` | Commits up to 20 text files (or deletions) to one of your branches. The first line follows Conventional Commits; the server adds who wrote it | Write |
| `open_pr` | Opens a pull request from one of your branches to `master`. The title's type must fit the branch (`docs:` on `docs/`, `fix:` or `revert:` on `fix/` and `hotfix/`, and so on). The server writes who opened it and how it will merge; your text follows, marked as written by an agent | Write |
| `check_conflicts` | Whether a pull request merges cleanly, and if not, which kind of conflict and how a person resolves it | Read |
| `merge_pr` | Merges with the branch type's strategy, after its checks | Write; approval when risky |
| `list_stale_branches` | Merged branches; `test/` branches whose pull request was closed or that had no commit for a week; other branches with no commit for 30 days (by default). Leaves out `master`, protected branches and any branch with an open pull request. Returns the list's target and fingerprint | Read |
| `delete_branches` | Deletes an exact list of branches | Write; always an approval |
| `create_release_tag` | Tags a commit on `master` that deployed to staging successfully: `staging-YYYY.MM.DD.N`, with the deployment in the tag's message | Write |

## The rules the server keeps

- **Agents write only to their own branches** (D78). `create_branch` records the branch and who created it in the ops store (schema 6, table `git_branches`). `commit_files` and `open_pr` refuse any other branch, `master` included, and only the identity that created a branch may write to it. Agents never commit the merge gate's own files: `.github/`, `ops/scanners/`, `ops/policy.yaml`, `.gitleaksignore`.
- **Merging** (D79):
  - **Strategy by branch type:** squash for `feat/`, `fix/`, `docs/` and `chore/`, with the pull request's title and number as the commit; a merge commit for `release/` and `hotfix/`; `test/` is never merged. Shared branches are never rebased.
  - **Before merging:** the pull request must be open, not a draft, from this repository, aimed at `master`, and not labelled `ai-flagged`. The merge gate (**Security scanners**) must have passed, every check run must be finished with none failed, and `check_conflicts` must say clean.
  - **When it needs your approval:** when the risk score (the same as for deploys) reaches 3. The approval is for the head commit; GitHub gets that commit with the merge and refuses if the branch moved. The checks run before the approval is looked at, so a blocked merge doesn't use one up.
  - **Agent branches** are deleted after their merge.
- **Conflicts are classified, never resolved:**

| Kind | Found by | How a person resolves it |
|---|---|---|
| `alembic_heads` | The migrations at the pull request's head and at `master`'s head: two revisions with nothing pointing back at them. Git sees no conflict, but `alembic upgrade head` fails | Point the new migration's `down_revision` at `master`'s head, or add a merge migration (`alembic merge heads`), and review both |
| `lock_file` | `package-lock.json` changed on both sides | Merge `master` into the branch, then run `npm install` |
| `binary` | A binary file (images, PDFs, fonts) changed on both sides | Pick one version, or redraw it (the ER diagram) |
| `code` | GitHub's test merge fails | Merge `master` into the branch and resolve by hand |

- **Cleanup needs an approval of the exact list** (D80). The fingerprint is a hash over `name@commit` for each branch, in name order. Ask with `request_approval` on cicd: action `cleanup`, target `branches:<how many>`, and `branches` set to the names. The approval page lists each branch and its commit. If a branch moves, or the list changes, the approval doesn't match and nothing is deleted. Branches with open pull requests and `master` are refused before any approval is used.
- **Release tags only mark deployed commits** (D81): commits on `master` with a deployment that succeeded in the ops store. A commit keeps the first staging tag it gets.
- **Who may** (D82): the deployment agent gets every tool (its write budget goes from 6 to 12 an hour). The console (`operator-console`) gets `merge_pr` and `delete_branches`, each always with an approval. The PR review agent gets `check_conflicts`. The monitoring agent and the incident agent get the two read tools.

## Set it up

### 1. Give lm-ops-git two more permissions (as `cmalili`, in the browser)

1. Open https://github.com/settings/apps/lm-ops-git/permissions
2. Under **Repository permissions**, set **Contents** to **Read and write** and **Actions** to **Read-only**. Leave the others as they are (Checks: Read-only, Pull requests: Read and write, Metadata: Read-only).
3. **Save changes**. GitHub asks the installation to accept them.
4. Open https://github.com/settings/installations, click **Configure** beside **lm-ops-git**, then **Review request** and **Accept new permissions**.

Until then the review tools keep working; only the new tools fail, and `--check` says which permission is missing.

### 2. Update the code and the store (as `lmops`)

Open the shell with `sudo machinectl shell lmops@` (pasted on its own), then:

```bash
cd ~/loan-manager && git pull --ff-only
~/.local/share/lm-ops/venv/bin/python -m ops.events --env-file ~/.config/lm-ops/events.env init
~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env --check
```

`init` brings the store to schema 6. The check should end with `Git operations, Contents: Read and write (branches, commits, merges, tags): OK.` and the same for `Actions: Read-only`.

### 3. Restart the git and cicd servers

Ctrl+C in each one's terminal, then start it again. The git server has the new tools; cicd can ask for cleanup approvals.

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env
```
```bash
~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
```

If a start fails with `address already in use`, an old copy is still running: `pgrep -af "ops\.servers\.git"` finds it, `pkill -f "ops\.servers\.git --env-file"` stops it.

## Demo (screenshot 2 for item 14a)

As `lmops`, in `~/loan-manager`, with the deployment agent's key:

```bash
PY=~/.local/share/lm-ops/venv/bin/python
GIT="--url http://127.0.0.1:18102/mcp --key-file $HOME/.config/lm-ops/keys/deployment-agent-staging.key"
CI="--url http://127.0.0.1:18101/mcp --key-file $HOME/.config/lm-ops/keys/deployment-agent-staging.key"
```

1. **An agent's branch, commit and pull request.** The demo migration starts from the first revision, `b10787dd0d5f`, while `master` is already at `2960f8f6d267`:
   ```bash
   $PY -m ops.console.call $GIT call create_branch '{"name": "test/alembic-heads-demo", "reason": "item 14a demo"}'
   cat > /tmp/item14a-commit.json <<'EOF'
   {"branch": "test/alembic-heads-demo", "message": "test(db): a migration from an older revision", "files": [{"path": "backend/alembic/versions/9a1d3c5e7f20_item14a_demo.py", "content": "\"\"\"Item 14a demo: never merged.\"\"\"\n\nrevision = \"9a1d3c5e7f20\"\ndown_revision = \"b10787dd0d5f\"\nbranch_labels = None\ndepends_on = None\n\n\ndef upgrade() -> None:\n    pass\n\n\ndef downgrade() -> None:\n    pass\n"}]}
   EOF
   $PY -m ops.console.call $GIT call commit_files "$(cat /tmp/item14a-commit.json)"
   $PY -m ops.console.call $GIT call open_pr '{"branch": "test/alembic-heads-demo", "title": "test(db): a migration from an older revision", "body": "Item 14a demo: shows the two-Alembic-heads check. Never merged; closed and deleted after the demo."}'
   ```
   CI's integration tests fail on this pull request too (`alembic upgrade head` refuses two heads), which is the point.
2. **The conflict check.** Use the number from the last step:
   ```bash
   $PY -m ops.console.call $GIT call check_conflicts '{"pr": N}'
   ```
   Expected: `"status": "conflicts"`, `"mergeable": true` (GitHub sees nothing), `"alembic_heads"` with two revisions, and a conflict of kind `alembic_heads` with its resolution.
3. **No merge.**
   ```bash
   $PY -m ops.console.call $GIT call merge_pr '{"pr": N, "head_sha": "<head_sha from step 2>", "reason": "item 14a demo"}'
   ```
   Refused: `CONFLICT`, `test/alembic-heads-demo is a test/ branch: demos are never merged.`
4. **Screenshot 2, one image:** the pull request's page in GitHub (opened by `lm-ops-git[bot]`, the server's header, the conventional title) beside the terminal with step 2's answer.
5. **Tidy up with a cleanup.** Close the pull request in GitHub (**Close pull request** at the bottom), then list what can go:
   ```bash
   $PY -m ops.console.call $GIT call list_stale_branches > /tmp/stale.json; cat /tmp/stale.json
   ```
   The list has the demo branch (its pull request is closed), the old `test/` branches, the merged feature branches, and any other branch with no commit for 30 days. Build the approval request from it, leaving out what you want to keep (here your own `codex/frontend-redesign`; add more names to `keep`):
   ```bash
   $PY - <<'EOF'
   import json
   keep = {"codex/frontend-redesign"}
   names = [b["name"] for b in json.load(open("/tmp/stale.json"))["branches"] if b["name"] not in keep]
   json.dump({"action": "cleanup", "target": f"branches:{len(names)}", "reason": "stale branches after item 14a", "branches": names}, open("/tmp/cleanup.json", "w"))
   json.dump({"branches": names, "reason": "approved cleanup"}, open("/tmp/delete.json", "w"))
   print(len(names), "branches:", ", ".join(names))
   EOF
   $PY -m ops.console.call $CI call request_approval "$(cat /tmp/cleanup.json)"
   ```
   Approve it in GitHub (the run's page lists every branch and its commit), then:
   ```bash
   $PY -m ops.console.call $GIT call delete_branches "$(cat /tmp/delete.json)"
   ```
6. **A release tag** for what staging runs now (the newest succeeded deployment):
   ```bash
   CON="--url http://127.0.0.1:18104/mcp --key-file $HOME/.config/lm-ops/keys/deployment-agent-staging.key"
   $PY -m ops.console.call $CON call get_deployment_status '{"limit": 1}'
   $PY -m ops.console.call $GIT call create_release_tag '{"sha": "<that sha>", "reason": "item 14a demo"}'
   ```
   The tag shows at https://github.com/cmalili/loan-manager/tags

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check`: `Git operations, Contents ...: MISSING` | Setup step 1, including accepting the new permissions on the installation |
| `the ops store has schema version 5, this code needs 6` | `ops.events init` (setup step 2) |
| `PERMISSION_DENIED: ... agents write only to the branches they created` | Start the work with `create_branch` under the same key |
| `INVALID_INPUT: ... doesn't follow the branch conventions` | Lowercase, and one of the seven prefixes |
| `APPROVAL_REQUIRED` from `merge_pr` | The risk score is 3 or more: `request_approval` action `merge`, target `pr:N`, then approve |
| `APPROVAL_REQUIRED` from `delete_branches` after you approved | The list or a branch changed since: list again, ask again |
| `BUDGET_EXHAUSTED` | The deployer's 20 writes an hour are used up (12 until item 15a; a call that fails counts too) |

## How this maps to the lesson

| Lesson point | Where |
|---|---|
| Branch naming strategies | `create_branch` refuses names outside the seven prefixes; `merge_pr` reads the strategy from the prefix |
| Automated pull request creation | `commit_files` and `open_pr`, with the server's own header and the agent's text marked as untrusted |
| Merge strategies by branch type | Squash, merge commit, never (`test/`) |
| Conflict detection and classification | `check_conflicts`, including the Alembic split Git can't see; nothing resolved automatically |
| Stale branch cleanup | `list_stale_branches`, then deletion bound to the exact list by an approval |
| Release tagging | `create_release_tag` after a successful deploy |
| Safety | Agents write only to their own branches and never to the gate; merges keep every check and the approved head |

## Limits

- **Item 14b** ([`repo-health.md`](repo-health.md)) has the deployment agent tag its deploys and propose a weekly cleanup; no agent merges or opens pull requests on its own.
- **Agents' commits are whole-file writes** (up to 20 text files of 100 KB), not patches: a file changed on `master` meanwhile is caught by `check_conflicts` and GitHub, not merged line by line.
- **Stale means merged, quiet, or a finished demo.** A branch merged by squash and then updated looks unmerged; it shows up once it's quiet for the threshold. Only the 100 most recently updated closed pull requests are looked at.
- **Repository health** (open pull requests, stale branches, time to merge) is on the Repository dashboard since item 14b.
