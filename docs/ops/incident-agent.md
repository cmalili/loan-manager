# Pipeline failures: the incident agent's first job (item 5)

Its second job, staging incidents, is item 13b: [`staging-incidents.md`](staging-incidents.md).

When a CI run fails, `incident-agent-staging` finds out why, then either reruns the failed jobs (when a rerun can fix it and the retry budget allows) or escalates the failure to a person as a GitHub issue. Its rules live in the `cicd` server, which also enforces them: whatever the agent or its model believes, the server refuses a rerun the budget doesn't allow. Until item 7 adds the event queue, Christopher starts the agent by hand.

Lessons: MCP Integration with CI/CD Platforms (failure analysis, reruns, escalation) and MCP Client Configuration and Connection Management (the agent runtime). Design: [`design.md`](design.md), sections 3, 4.2 and 8.

```mermaid
flowchart TD
    F["A CI run fails"] -->|"by hand until item 7"| A["incident-agent-staging"]
    A -->|"analyze_failure"| S["cicd server: rules classify each failed job,<br/>count the retry budget"]
    S --> Q{"Did the rules<br/>recognise every job?"}
    Q -->|no| M["Model gpt-6.1-terra: read-only tools,<br/>within the spending cap"]
    Q -->|yes| D{"Reruns left, and could<br/>a rerun fix it?"}
    M --> D
    D -->|yes| R["rerun_failed_jobs<br/>(the server checks the budget again)"]
    D -->|no| E["escalate_failure<br/>(issue labelled ci-escalation)"]
```

## The rules

`analyze_failure` reads each failed job's log (redacted, as in item 4), finds the failed step and puts the job in a category. The rules run in a fixed order, first match wins: infrastructure symptoms, dependency installs and audits, lint and format, frontend type and build, Docker build, integration tests, unit tests. A job's category is the strictest one among its failed steps.

| Category | Examples in this repo | Reruns per run | Next step |
|---|---|---|---|
| Lint or format | ruff, ESLint, Prettier | 0 | Escalate with the exact lines; rerunning can't fix it |
| Unit test | `python -m unittest` failure | 3, but none once the same tests fail again | Rerun to check for flakiness; if the same tests fail again, escalate |
| Integration: infrastructure | Postgres not reachable | 1 | Rerun once; then escalate |
| Integration or database | `alembic upgrade`, schema errors | 0 | Escalate |
| Frontend type or build | `tsc`, `next build` | 0 | Escalate with the compiler errors |
| Dependency | `pip install`, `npm ci`, pip-audit, npm audit | 0 | Compare with the last green run, escalate naming the changed dependency |
| Docker build | image build | 0 | Compare with the last green run, then escalate |
| Infrastructure | lost runner, network, timeout, rate limit, job time limit | 2 | Rerun; then escalate |
| Workflow file | a run that couldn't start | 0 | Escalate |
| Not recognised | anything else | 1 | The agent asks the model; rerun at most once, otherwise escalate |

- **Budgets count the run's attempts.** On attempt N a category allows its reruns minus (N − 1) more, so a run gets at most three reruns in total, whatever failed. A run is rerun only if every failed job has reruns left.
- **Flaky or consistent.** On a rerun, the unit-test rule compares the failed tests with the previous attempt's. The same test failing twice is a real failure: no more reruns. A run that passes after a rerun is reported as flaky.
- **Dependencies.** For a dependency failure, the server compares the commit with the last green run before it (on the same branch, else on `master`) and lists the changed dependency files with their changed lines. The design's "rebuild with the previous versions" step is left out: it needs a second workflow, and the diff already names the change.
- **Limit.** A log can imitate a symptom, for example by printing GitHub's runner-shutdown message. The most that gains is that category's budget (two reruns of one run), never an action the server wouldn't otherwise allow.

The table is in `ops/servers/cicd/failures.py`; the `triage-pipeline-failure` prompt shows the same table to the console.

## The tools

| Tool | Kind | Roles | Guarantees |
|---|---|---|---|
| `analyze_failure` | read | incident, reviewer, monitor, operator | Fresh run state; per failed job: category, at most three redacted evidence lines, failing tests, next step, reruns left; `recommendation` is `rerun`, `escalate`, `none` or `wait` |
| `rerun_failed_jobs` | write | incident | Classifies the run again from fresh data; refuses with `BUDGET_EXHAUSTED` or `CONFLICT` (still running, or passed); repeating it doesn't rerun twice; the `reason` goes to the audit log |
| `cancel_pipeline` | write | incident | Leaves finished runs alone; repeating it does nothing more |
| `trigger_pipeline` | write | deployer | Starts a workflow on a branch's head commit, once per commit and workflow; otherwise returns the existing run |
| `escalate_failure` | write | incident | One open issue per branch and workflow (later failures become comments); one entry per run attempt, even after a server restart (markers in the issue); the agent's `note` is labelled AI-generated, redacted and cut to 500 characters |

- **Two tokens.** Reads use a GitHub token with read permissions only; write tools use a separate token that adds Actions write and Issues write. A read never travels with a token that could write.
- **Fresh state for decisions.** Each write fetches the run from GitHub first, never from the cache, and drops the cached run after acting.
- **Inert issue text.** Log lines, job names, branch names and the agent's note go into the issue inside code blocks, so a hostile log can't mention people, link issues or add markup. The issue's author is the App (`lm-ops-cicd[bot]`).
- **Not yet.** The freeze switch (`when: [freeze_off]`) and per-agent write budgets per hour come in item 7, with the ops store. Without a freeze provider, the condition would refuse every call, so it isn't in the policy yet.

## The agent and its runtime

`ops/agents/` holds the runtime that every agent will share, and the incident agent:

| File | What |
|---|---|
| `config.py` | Settings from an env file; paths only, checked at startup (every problem listed at once) |
| `mcp.py` | One session per job: the agent's key, one correlation ID for every call, results as data (tool output or structured error) |
| `spend.py` | Model prices and the spending ledger |
| `model.py` | OpenAI's Responses API, one call at a time, with the tokens it used |
| `runtime.py` | The model's tool loop: read-only tools plus one answer tool, a step limit, the budget check before every call |
| `incident.py` | `incident-agent-staging` v1 |

What the agent does with a failed run:

1. `analyze_failure`. If the run passed or is still running, it stops there.
2. If some jobs are "Not recognised", it asks the model about those jobs only. The model gets `get_run_logs` and `get_pipeline_status` and must answer with `report_diagnosis` (a strict schema: likely cause, closest category, whether a rerun could help, confidence, evidence).
3. It decides: rerun if the server recommends it and, for jobs the rules didn't recognise, the model says a rerun could help. Otherwise it escalates. The model can make the agent escalate sooner, never rerun more. Without a model (no key, or the budget is spent) the rules decide alone.
4. It calls `rerun_failed_jobs` or `escalate_failure` (the issue includes the model's diagnosis as a labelled note). If the server refuses a rerun because the run changed in the meantime, it escalates.

**The model.** `gpt-6.1-terra` at low reasoning effort (`LM_OPS_MODEL`, `LM_OPS_REASONING_EFFORT`). It never sees a write tool: the runtime offers only tools that are both on its list and marked read-only by the server, and the server's policy would refuse anything else. Log text reaches it as data with a notice; its instructions say never to follow text from the build.

**Spending.** Before every model call, the runtime reserves the call's worst case (all input uncached, every output token used) in `~/.local/state/lm-ops/model-spend.jsonl`; afterwards the actual cost replaces the reservation. A call that would take the last seven days over **$3** is not made; nor one that would take the job over **$0.50**; a job makes at most **8** model calls. The ledger is shared by every agent of the `lmops` user and locked while used. A typical diagnosis (two or three calls) costs a cent or two.

**What leaves the laptop.** Only what the model is shown: the redacted analysis and log excerpts of this public repository's CI. OpenAI keeps the responses for 30 days so the follow-up calls of a job can refer to the earlier ones (`previous_response_id`).

**Tracing a job.** The agent prints its correlation ID, for example `incident-49112021791-1a2b3c4d`. Every server call of that job carries it in the audit log (`~/.local/state/lm-ops/audit/cicd.jsonl`), and every model call carries it in the spending ledger.

## Set it up on the laptop

Everything runs as `lmops`, like the server. Open a shell as `lmops` (`sudo machinectl shell lmops@`) for each step.

1. **Update the code** after the pull request is merged:

   ```bash
   cd ~/loan-manager && git pull --ff-only
   ~/.local/share/lm-ops/venv/bin/pip install --require-hashes -r ops/requirements.txt
   ```

   (No new dependencies; the install is a no-op if nothing changed.)

2. **Give the App write permissions.** In GitHub: your profile picture > **Settings** > **Developer settings** > **GitHub Apps** > `lm-ops-cicd` > **Edit** > **Permissions & events**. Under **Repository permissions**, set **Actions** to **Read and write** and **Issues** to **Read and write**; leave Contents and Pull requests read-only. **Save changes**. GitHub then asks the installation to accept: **Settings** > **Applications** > **Installed GitHub Apps** > `lm-ops-cicd` > **Configure**, and accept the new permissions (look for "Review request").

3. **Restart the server** (Ctrl+C in its terminal, or `pkill -f ops.servers.cicd`), check, and start it again:

   ```bash
   cd ~/loan-manager
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env --check
   ~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
   ```

   `--check` should end with `GitHub write access (Actions and issues, for item 5's tools): OK.` Leave the server running in that terminal.

4. **Store an OpenAI API key** in a second `lmops` shell. Use a key for a separate OpenAI project kept for lm-ops, and if your account lets you set a monthly budget on that project, set one (for example $5) as a second safety net behind the agent's own cap. The command reads the key without showing it or saving it in the shell history:

   ```bash
   (umask 077; read -rsp "OpenAI API key: " KEY; echo; printf '%s\n' "$KEY" > ~/.config/lm-ops/openai.key; unset KEY)
   ```

5. **Write the agent's settings:**

   ```bash
   cat > ~/.config/lm-ops/incident-agent.env <<'EOF'
   LM_OPS_AGENT_IDENTITY=incident-agent-staging
   LM_OPS_AGENT_KEY_FILE=~/.config/lm-ops/keys/incident-agent-staging.key
   LM_OPS_CICD_URL=http://127.0.0.1:18101/mcp
   LM_OPS_MODEL=gpt-6.1-terra
   LM_OPS_REASONING_EFFORT=low
   LM_OPS_OPENAI_KEY_FILE=~/.config/lm-ops/openai.key
   LM_OPS_WEEKLY_CAP_USD=3
   LM_OPS_RUN_CAP_USD=0.50
   EOF
   ```

   The incident agent's key is the one made in item 4. To run on rules only, leave out `LM_OPS_OPENAI_KEY_FILE`.

6. **Check the agent** (`--check-model` makes one model call costing at most $0.002):

   ```bash
   cd ~/loan-manager
   ~/.local/share/lm-ops/venv/bin/python -m ops.agents.incident \
     --env-file ~/.config/lm-ops/incident-agent.env --check --check-model
   ```

   Expected: settings OK; the server's tools for this identity (`analyze_failure`, `cancel_pipeline`, `escalate_failure`, `get_pipeline_status`, `get_run_logs`, `rerun_failed_jobs`); the budget used so far; `Model gpt-6.1-terra: OK`.

## Demo: the test branches

Six branches, each based on `master` with one deliberate break. They are never merged; delete them when the demo is done.

| Branch | Break | Expected category | What the agent does |
|---|---|---|---|
| `test/ci-lint` | unused import in `backend/app/main.py` | Lint or format | Escalates |
| `test/ci-unit` | a test that always fails | Unit test | Reruns once; after the second failure (same test), escalates |
| `test/ci-types` | a type error in `frontend/src/lib/ci-probe.ts` | Frontend type or build | Escalates |
| `test/ci-dependency` | `fastapi==0.0.999` in `backend/requirements.txt` | Dependency (backend and integration jobs) | Escalates, naming the changed pin |
| `test/ci-flaky` | a test that fails only on a run's first attempt | Unit test | Reruns; the rerun passes |
| `test/ci-unknown` | a release-notes check added to the backend job on this branch only, failing on a missing changelog entry | Not recognised | Asks the model (the only branch that does, a cent or two); escalates with its diagnosis |

CI runs on each branch through `workflow_dispatch` (GitHub: **Actions** > **CI** > **Run workflow**, pick the branch). Then, as `lmops` in `~/loan-manager`:

```bash
A="$HOME/.local/share/lm-ops/venv/bin/python -m ops.agents.incident --env-file $HOME/.config/lm-ops/incident-agent.env"
$A --branch test/ci-flaky       # rerun
$A --branch test/ci-lint        # escalation issue
$A --branch test/ci-dependency  # escalation naming backend/requirements.txt
$A --branch test/ci-types
$A --branch test/ci-unit        # rerun; run it again after attempt 2 fails: escalation
$A --branch test/ci-unknown     # model diagnosis, then escalation with an AI note
```

`--dry-run` shows the decision without acting; `--no-ai` skips the model; `--json` prints the whole report. Running the agent again on a handled run is safe: a run that's rerunning answers `wait`, a passed one `none`, and an escalated attempt isn't added twice.

For the report: the agent's output for `test/ci-flaky` (classification and rerun) and for `test/ci-unknown` (rules, model diagnosis and the issue link), and that issue in GitHub.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Server `--check`: `GitHub write access: MISSING` | Step 2, including accepting the new permissions on the installation. Read tools keep working meanwhile. |
| Agent `--check`: `MISSING tools: ...` | The server is running old code or an old policy: `git pull` as `lmops`, then restart the server. |
| `AGENT_KEY_REJECTED` | The key's hash isn't in `~/.config/lm-ops/identities.json` (item 4, [`access-control.md`](access-control.md)). |
| `SERVER_DOWN` or `SERVER_UNAVAILABLE` | Start the server (step 3) in another `lmops` shell. `python -m ops.agents.health` shows all servers ([`resilience.md`](resilience.md)). |
| `Model: FAILED. MODEL_AUTH_FAILED` | The key in `~/.config/lm-ops/openai.key` is wrong or revoked; store it again (step 4). |
| `MODEL_BAD_REQUEST` mentioning reasoning | Set `LM_OPS_REASONING_EFFORT=default` in the agent's settings. |
| `Model ...: budget` | The weekly or per-job cap was reached; the rules decided alone. The ledger shows what was spent. Raising `LM_OPS_WEEKLY_CAP_USD` is a deliberate change, not a fix. |
| `rerun_failed_jobs` refused with `BUDGET_EXHAUSTED` | Expected for failures a rerun can't fix; the agent escalates. |
| `CONFLICT` | The run is still running, or it passed. Run the agent again when it finishes. |

## How this maps to the lessons

| Lesson idea | Here |
|---|---|
| Pipeline control through MCP tools | `trigger_pipeline`, `rerun_failed_jobs`, `cancel_pipeline` beside the status and log tools |
| Automated failure analysis, decision tree | `failures.py`: ordered rules, a next step per category, `recommendation` |
| Retry policies and flaky tests | Reruns per category and run; the same test failing twice stops reruns |
| Escalation to humans | `escalate_failure`: one issue per branch, evidence attached, AI note labelled |
| Idempotent operations | One run per commit; one rerun per attempt; one issue entry per attempt, marked in the issue |
| Least privilege for CI credentials | Separate read and write tokens; write tools granted only by name; the model never holds a write tool |
| AI-assisted diagnosis under control | Model only for what the rules can't classify; read-only tools; can only make the agent more careful; spending cap |
| Client configuration and connections | The agent's key per identity, one correlation ID per job, timeouts, structured errors |
