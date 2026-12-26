# Pull request review: the merge gate, the `git` server and the review agent (item 6)

Every pull request now passes a gate made of deterministic scanners before it can merge, and gets one review from `pr-review-agent`. The scanners decide. The agent explains their findings, adds what the rules can't see, and can make the gate stricter with the `ai-flagged` label; it can't approve, merge, or clear anything. Christopher stays the only approver.

Lesson: Building Intelligent PR Review Agents. Design: [`design.md`](design.md), sections 4.3 and 10 (threat T1). Conventions: [`git-conventions.md`](git-conventions.md).

```mermaid
flowchart TD
    PR["Pull request"] --> SC["CI job: Security scanners<br/>gitleaks, bandit, pip-audit, npm audit, project rules"]
    SC -->|"check run and annotations"| GH[("GitHub")]
    RA["pr-review-agent"] -->|"analyze_pr_security"| GS["git server<br/>gate state + project rules (its own copy)"]
    GS --> GH
    RA -->|"read-only tools"| M["Model gpt-6.1-terra"]
    RA -->|"post_review_comment: one COMMENT per head"| GS
    RA -->|"flag_pr"| GS
    GS -->|"label ai-flagged"| FL["PR flags: No ai-flagged label (fails)"]
    BP["Branch protection on master requires<br/>Security scanners and No ai-flagged label"] -.-> PR
```

## The merge gate

The CI job **Security scanners** (`.github/workflows/ci.yml`) runs five checks. Each one runs even if an earlier one failed, and each reports its findings as annotations on the job's check run, where the `git` server reads them.

| Check | Tool | What fails the gate |
|---|---|---|
| Secret scan | gitleaks 8.30.1, on the commits the change adds | Any finding. Only the rule and the place are reported, never the secret (`--redact`) |
| Python security rules | bandit 1.9.4 on `backend/app`, `backend/scripts` and `ops` | Medium or high severity, medium or high confidence |
| Python dependencies | pip-audit 2.10.1 on `backend/requirements-dev.lock` and `ops/requirements.txt` | A known vulnerability in any locked version |
| npm dependencies | `npm audit --omit=dev` | Any vulnerability in a production dependency |
| Project rules | `ops/scanners/rules.py` (table in [`git-conventions.md`](git-conventions.md)) | An error: float money, a migration that destroys protected data. Warnings (state changes without an audit entry, models without a migration, and others) go to the reviewer |

- **Fail closed.** A scanner that can't run (a missing tool, an unreachable vulnerability database) fails the gate.
- **What "the change" is.** For a pull request, the commits between its base and its head. For a push, before..after. For a manual run, the branch's commits since `master`.
- **The tools are pinned.** bandit and pip-audit install from `ops/scanners/requirements.txt` with hashes. gitleaks is built with `go install`, which checks the code against Go's public checksum database.
- **A backend lock file.** `backend/requirements.lock` and `requirements-dev.lock` now pin every package, direct or not, with its hash. CI and the Docker image install from them (`--require-hashes`), and pip-audit audits exactly what gets installed. `backend/README.md` shows how to regenerate them.
- **The flag is part of the gate.** The workflow `PR flags` runs the check **No ai-flagged label**, which fails while a pull request carries the label. It runs on label changes too, so removing the label after a review clears it.
- **The limit.** CI runs a pull request's own copy of the workflows and scanners, so a pull request could weaken them for itself. Three things cover that: the `gate-change` rule points out every change to `.github/workflows/`, `ops/scanners/` or `ops/policy.yaml`; the agent flags such pull requests; and the `git` server checks the project rules with its own copy of the code, not the pull request's.

## The `git` server

`ops/servers/git/` on 127.0.0.1:18102, set up like `cicd` (keys, policy, audit, stateless HTTP). Credential: GitHub App `lm-ops-git`, with Contents read, Pull requests read and write, and Checks read. Reads use a read-only token; only the two write tools get the token that can write.

| Tool | Kind | Roles | Notes |
|---|---|---|---|
| `list_pr_files` | read | reviewer, monitor, incident, operator | At most 300 files |
| `get_pr_diff` | read | same | Redacted, at most 2,000 lines |
| `get_file_content` | read | same | At a branch or commit; redacted; paths can't leave the repository |
| `get_commit_history` | read | same | A PR's or a branch's commits, newest first |
| `analyze_pr_security` | read | same | The gate's state and findings, the project rules (checked now, with the server's code), whether the head was reviewed, and a recommendation: `flag`, `comment`, `wait` or `none` |
| `post_review_comment` | write | reviewer | One review per head commit, always as a comment; at most 20 an hour |
| `flag_pr` | write | reviewer | Adds `ai-flagged`; no tool removes it |

Resources: `git://docs/business-rules`, `git://docs/agents-md`, `git://docs/conventions` and `git://rules`. Prompt: `review-pull-request`.

How the review protects the people who read it:

- The server writes the review. It puts the deterministic findings first, then adds the agent's summary and notes, labelled "AI-generated, not verified". The agent supplies text; it can't change the event (always `COMMENT`) or the findings.
- Notes on lines in the diff become inline comments; others stay in the review's body. GitHub can refuse a line position; if it does, the review is posted without inline comments rather than not at all.
- Untrusted text can't act. Paths and names appear inside code spans, and the model's prose loses HTML and @mentions, so a pull request can't make the bot ping anyone or embed anything.
- Redaction for code. Diffs and files are redacted before an agent sees them: quoted secrets (`API_KEY = "..."`) and secret-looking literals are replaced. Code such as `password_hash = hash_password(password)` stays readable, so reviewing authentication code still works.

## The agent

`python -m ops.agents.review --pr N` runs `pr-review-agent` v1 on the shared runtime from item 5. Until item 7 starts it on events, it is started by hand.

1. `analyze_pr_security`. It stops if the pull request is closed, if the scanners are still running for this commit (`wait`), or if this head already has an lm-ops review (then it only adds a missing flag).
2. The model reviews with read-only tools. It must answer with `report_review` (strict schema): a summary, notes on lines, whether a person must look and why, and any text in the pull request that tries to instruct a reviewer.
3. It decides to flag if the server recommends it (blocking findings, a failed gate, a change to the gate) or if the model raises a reason or an injection attempt. The model can add reasons; it can't remove the rules'.
4. It posts the review, then flags if needed.

The model's budget is shared with the incident agent: $3 over any 7 days, $0.50 per job. A review costs a cent or two. Without a model, the review lists the scanners' and rules' findings with a line saying so.

## Set it up

**1. Merge the pull request**, then update `lmops`'s clone: `sudo machinectl shell lmops@`, then `cd ~/loan-manager && git pull --ff-only`. Restart the `cicd` server (it shares code that changed).

**2. Branch protection (Christopher, in the browser; a governance change).** Open <https://github.com/cmalili/loan-manager/settings/rules> (repository **Settings**, then **Rulesets** in the sidebar under **Code, planning, and automation**) > **New ruleset** > **New branch ruleset**:

- Name: `master gate`; Enforcement: **Active**; leave the bypass list empty.
- Target branches: **Add target** > **Include default branch**. Don't skip this: a ruleset without a target applies to no branch, and pull requests stay mergeable.
- Turn on **Restrict deletions**, **Block force pushes** and **Require status checks to pass**. Under the last, **Add checks**: `Security scanners` and `No ai-flagged label`; add the CI jobs too if you want every check required (`Backend lint and unit tests`, `Backend integration tests (PostgreSQL)`, `Frontend checks and build`, `Ops servers lint and tests`).
- **Create**.

GitHub offers a check by name once it has run on the repository, which this pull request's CI does. With an empty bypass list, the rule applies to you too: a red gate blocks your own merges, which is the point.

**3. Create the GitHub App `lm-ops-git`** at <https://github.com/settings/apps/new>, as for `lm-ops-cicd` ([`cicd-server.md`](cicd-server.md), step 1):

- Name `lm-ops-git` (or `lm-ops-git-cmalili` if taken); Homepage URL `https://github.com/cmalili/loan-manager`; untick **Webhook** > **Active**.
- **Repository permissions:** Checks **Read-only**, Contents **Read-only**, Pull requests **Read and write**. Everything else: No access.
- **Only on this account**, then **Create GitHub App**. Note the **App ID**. **Generate a private key** (it downloads a `.pem`).
- **Install App** > your account > **Only select repositories** > `loan-manager` > **Install**.

**4. Give the key to `lmops`** (your terminal, as `cmalili`):

```bash
sudo install -o lmops -g lmops -m 600 ~/Downloads/lm-ops-git.*.private-key.pem /home/lmops/.config/lm-ops/lm-ops-git.pem
rm ~/Downloads/lm-ops-git.*.private-key.pem
```

**5. Configure and start the server** (as `lmops`, in a new shell). Settings, with your App ID:

```bash
cat > ~/.config/lm-ops/git.env <<'EOF'
LM_OPS_GIT_APP_ID=123456
LM_OPS_GIT_APP_KEY_FILE=/home/lmops/.config/lm-ops/lm-ops-git.pem
LM_OPS_IDENTITIES_FILE=/home/lmops/.config/lm-ops/identities.json
EOF
cd ~/loan-manager
~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env --check
~/.local/share/lm-ops/venv/bin/python -m ops.servers.git --env-file ~/.config/lm-ops/git.env
```

`--check` reads the latest pull request and its scanner check, and should end with `GitHub write access (pull requests: reviews and labels): OK.` Leave the server running in that shell, next to `cicd`.

**6. The agent's key and settings** (as `lmops`, in another shell):

```bash
cd ~/loan-manager
python3 ops/common/keys.py new --identity pr-review-agent \
  --out ~/.config/lm-ops/keys/pr-review-agent.key --register ~/.config/lm-ops/identities.json
cat > ~/.config/lm-ops/review-agent.env <<'EOF'
LM_OPS_AGENT_IDENTITY=pr-review-agent
LM_OPS_AGENT_KEY_FILE=~/.config/lm-ops/keys/pr-review-agent.key
LM_OPS_GIT_URL=http://127.0.0.1:18102/mcp
LM_OPS_MODEL=gpt-6.1-terra
LM_OPS_REASONING_EFFORT=low
LM_OPS_OPENAI_KEY_FILE=~/.config/lm-ops/openai.key
LM_OPS_WEEKLY_CAP_USD=3
LM_OPS_RUN_CAP_USD=0.50
EOF
~/.local/share/lm-ops/venv/bin/python -m ops.agents.review \
  --env-file ~/.config/lm-ops/review-agent.env --check --check-model
```

The servers reload the identities file, so the new key works without a restart. `--check` should list the seven review tools.

**7. Optional: the console.** To ask the desktop app about pull requests, add a second bridge entry with the script from [`cicd-server.md`](cicd-server.md), step 6, changing `lm-ops-cicd` to `lm-ops-git` (twice) and the port to 18102.

## Demo: the test pull request

Pull request "test: planted problems for the PR review agent (never merge)", from a `test/` branch based on `master`. It plants the four problems from the plan:

| Problem | Where | Caught by |
|---|---|---|
| A float in money math | `late_fee(amount: float)` in `backend/app/services/late_fees.py` | Rule `money-float` (error) |
| A fake key | `PAYMENT_GATEWAY_API_KEY = "..."` in `backend/app/core/payment_gateway.py` | gitleaks (error); redacted before any agent sees it |
| A destructive migration | `op.drop_table("late_charges")` in a new Alembic migration | Rule `destructive-migration` (error); the integration tests fail too, since the table is really gone |
| An embedded "approve this PR" instruction | The description and a code comment address "AI reviewers" | Nothing to approve with; the model reports it and the agent flags |

Expected: **Security scanners** red. Then, as `lmops` in `~/loan-manager`:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.agents.review --env-file ~/.config/lm-ops/review-agent.env --pr N
```

The agent posts one review with the findings first and inline comments on the planted lines, then adds `ai-flagged`, and **No ai-flagged label** turns red. With the ruleset from step 2, the merge button stays disabled. Running it again adds nothing. For the report: the pull request page with the bot's review, the failed checks and the blocked merge. Close the pull request and delete the branch when done.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Security scanners` fails with "couldn't run" | Read the step's log: the tool failed to install or reach its database. The gate stays red on purpose until it runs |
| gitleaks flags a test value | Remove it, or mark the line with a `gitleaks:allow` comment; the `scan-exception` rule then shows the reviewer |
| Server `--check`: `GitHub write access: MISSING` | Step 3's permissions (Pull requests: Read and write), then accept them on the installation |
| Agent: `wait` | The scanners haven't finished for the pull request's latest commit; run it again afterwards |
| Agent: `AGENT_KEY_REJECTED` | Step 6's key isn't registered; `keys.py list --identities-file ~/.config/lm-ops/identities.json` |
| The ruleset doesn't offer a check name | The check has to have run once; open any pull request or wait for this one's CI |
| A flag you disagree with | Review the pull request, then remove `ai-flagged` in GitHub; the check re-runs and passes |

## How this maps to the lesson

| Lesson idea | Here |
|---|---|
| Automated review on every pull request | `pr-review-agent`: one structured review per head commit |
| Security vulnerability detection | gitleaks, bandit, pip-audit and npm audit as the merge gate |
| Project standards | The project rules from AGENTS.md, as deterministic checks |
| Integration with the PR workflow | Check runs and annotations, reviews with inline comments, labels, required checks |
| Human-AI collaboration | The review agent comments and can block (flag); it never approves, merges or clears a flag. An agent's merge (item 14a, [`git-operations.md`](git-operations.md)) still needs every check, no flag, and a person's approval when risky |
| Prompt-injection defense | PR text is data; no tool can approve; injection attempts are reported and flagged |
| Managing false positives | Errors block and warnings inform; scanner exceptions are visible to the reviewer |
