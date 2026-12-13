# The `cicd` MCP server (build item 3)

The first MCP server of the ops layer ([design](design.md), section 4.2). It answers questions about CI: which runs passed or failed, why a job failed, and which images a commit published. Since item 5 it also classifies failures and has write tools (rerun, cancel, trigger, escalate) for the roles that hold them: see [`incident-agent.md`](incident-agent.md). This guide covers the server and its read tools.

Lesson: **MCP Server Design Patterns for Infrastructure**. The table at the end maps each idea in the lesson to the code.

## What it offers

| Kind | Name | What it gives |
|---|---|---|
| Tool | `get_pipeline_status` | Runs for a branch, a pull request or a commit (default: `master`), newest first, with each run's jobs and failed steps |
| Tool | `get_run_logs` | For a run's failed jobs (or one named job): the failed step, its exit code, its error lines and the last lines of its output |
| Tool | `list_artifacts` | Files a run uploaded, and the images published to GHCR for its commit, with digests and `docker pull` commands |
| Resource | `cicd://workflows` | The repository's workflows |
| Resource | `cicd://workflows/{file}` | A workflow file as it is on `master` |
| Resource | `cicd://docs/release-checklist` | The release checklist from `docs/deployment.md` |
| Resource | `cicd://docs/migration-policy` | The migration policy from `docs/deployment.md` |
| Prompt | `triage-pipeline-failure` | Instructions for classifying a failed run with the failure categories in the design (section 4.2) |

Every tool answer includes `freshness`: `live` (fetched now), `cache` (within its time-to-live) or `stale` (GitHub is failing, so this is the last good answer, with a note saying so). Failures come back in one shape: a code, a message, a suggested fix, whether retrying is safe, and a correlation ID that finds the call in the audit log.

## How it fits together

```mermaid
flowchart LR
    APP["Claude desktop app<br/>(user cmalili)"] -->|stdio| BR["console bridge<br/>ops/console/bridge.py"]
    BR -->|"HTTP 127.0.0.1:18101/mcp<br/>operator-console key"| SRV["cicd server<br/>(user lmops)"]
    SRV -->|"installation tokens: 1 hour, this repo;<br/>read-only for reads, write for write tools"| GH["GitHub API<br/>Actions, contents, PRs, issues"]
    SRV -->|"anonymous pull token"| GHCR["ghcr.io<br/>image digests"]
    SRV --> AUD["audit log<br/>one JSON line per call"]
```

- The server runs as `lmops`, listens on 127.0.0.1 only, and refuses requests without a known key (HTTP 401) or with another host name in the `Host` header (protection against DNS rebinding from a web page).
- It reaches GitHub as its own GitHub App, `lm-ops-cicd`. Each token lasts at most an hour and covers only this repository. Reads use a token with read permissions only; the write tools (item 5) use a second token that adds Actions write and Issues write. Job logs are downloaded from GitHub's storage without a token.
- The Claude desktop app runs local MCP servers as programs that talk over standard input and output. The bridge is that program: it adds the `operator-console` key and forwards each request over HTTP (decision D13 in the design).
- Servers store only the SHA-256 of each key, in `~/.config/lm-ops/identities.json` under `lmops`.

Code: `ops/common/` (errors, cache, keys, audit, GitHub client, server base), `ops/servers/cicd/` (this server), `ops/console/bridge.py`, tests in `ops/tests/` (run on Python 3.10 in CI, job `ops`).

## Set it up

You need: PR merged, about 30 minutes, your browser signed in to GitHub, and two terminals.

### 1. Create the GitHub App (browser)

1. Open <https://github.com/settings/apps/new>.
2. **GitHub App name:** `lm-ops-cicd`. Names are unique across GitHub; if it's taken, use `lm-ops-cicd-cmalili`.
3. **Homepage URL:** `https://github.com/cmalili/loan-manager`.
4. **Webhook:** untick **Active** (webhooks come in item 7).
5. **Repository permissions:** Actions **Read-only**, Contents **Read-only**, Pull requests **Read-only**. Metadata becomes read-only by itself. Leave everything else at No access. (Item 5 raises Actions and Issues to Read and write: [`incident-agent.md`](incident-agent.md), step 2.)
6. **Where can this GitHub App be installed?** Only on this account. Click **Create GitHub App**.
7. On the App's page, write down the **App ID**.
8. Under **Private keys**, click **Generate a private key**. A `.pem` file downloads.
9. In the left menu, **Install App** > **Install** > **Only select repositories** > `loan-manager` > **Install**.

### 2. Give the private key to `lmops` (your terminal, as `cmalili`)

```bash
sudo install -d -o lmops -g lmops -m 700 /home/lmops/.config /home/lmops/.config/lm-ops
sudo install -o lmops -g lmops -m 600 ~/Downloads/lm-ops-cicd.*.private-key.pem /home/lmops/.config/lm-ops/lm-ops-cicd.pem
rm ~/Downloads/lm-ops-cicd.*.private-key.pem
```

If the App got another name, adjust the file name in the second command. The key now exists only under `lmops`, readable by `lmops` alone.

### 3. Create the operator-console key and register it (as `cmalili`)

Run these from inside your own clone of the repository (they assume `~/loan-manager`; the script path is relative to it):

```bash
cd ~/loan-manager && git switch master && git pull --ff-only
[ -f ~/.config/lm-ops/operator-console.key ] || python3 ops/common/keys.py new \
  --identity operator-console --out ~/.config/lm-ops/operator-console.key
HASH=$(python3 ops/common/keys.py hash --key-file ~/.config/lm-ops/operator-console.key) && echo "$HASH"
sudo -u lmops python3 - register --identities-file /home/lmops/.config/lm-ops/identities.json \
  --identity operator-console --sha256 "$HASH" < ops/common/keys.py
```

The key goes to a file only you can read, and is created only if it doesn't exist yet. Its hash (64 characters, 0-9 and a-f) goes into the server's identities file. The last command runs the key tool as `lmops`, which owns that file (`python3 -` reads the script from your clone); it keeps any other identities already registered and sets the key to expire in 90 days. The hash isn't secret, so it's fine on screen. Nothing is copied by hand: a hash with a missing character or an extra space is rejected. Roles are not set here: `ops/policy.yaml` gives `operator-console` the operator role ([access control](access-control.md)).

### 4. Install and configure the server (as `lmops`)

```bash
sudo machinectl shell lmops@
```

Then, in the `lmops` shell:

```bash
git clone https://github.com/cmalili/loan-manager.git ~/loan-manager   # first time; later: git -C ~/loan-manager pull
python3 -m venv --upgrade-deps ~/.local/share/lm-ops/venv
~/.local/share/lm-ops/venv/bin/pip install --require-hashes -r ~/loan-manager/ops/requirements.txt
```

If `python3 -m venv` says `ensurepip is not available`, run `sudo apt install python3.10-venv` in your own terminal (`lmops` can't use sudo), then repeat it.

Create the settings file (`nano ~/.config/lm-ops/cicd.env`), with your App ID:

```bash
LM_OPS_CICD_APP_ID=123456
LM_OPS_CICD_APP_KEY_FILE=/home/lmops/.config/lm-ops/lm-ops-cicd.pem
LM_OPS_IDENTITIES_FILE=/home/lmops/.config/lm-ops/identities.json
```

Other settings have defaults: port 18101, repository `cmalili/loan-manager`, audit log in `~/.local/state/lm-ops/audit/`. The settings file holds paths, not secrets.

### 5. Check, then start the server (as `lmops`)

```bash
cd ~/loan-manager
~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env --check
```

Expected: `Settings: OK`, then `GitHub (github-app): OK. Latest run for branch master: ...`, then one `GHCR:` line per image with its digest. A `FAILED` line names the problem and the fix. Then start it with the same command, without `--check`:

```bash
~/.local/share/lm-ops/venv/bin/python -m ops.servers.cicd --env-file ~/.config/lm-ops/cicd.env
```

Leave it running in this terminal (item 17 turns it into a service). In your other terminal:

```bash
curl -s http://127.0.0.1:18101/healthz                                         # {"status":"ok",...}
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:18101/mcp    # 401: no key
```

### 6. Connect the Claude desktop app (as `cmalili`)

Make an environment for the bridge:

```bash
python3 -m venv --upgrade-deps ~/.local/share/lm-ops/console-venv
~/.local/share/lm-ops/console-venv/bin/pip install --require-hashes -r ~/loan-manager/ops/requirements.txt
```

The desktop app reads its local MCP servers from `~/.config/Claude/claude_desktop_config.json`. Some versions open it from **Settings** > **Developer** > **Edit Config**; the Linux app used here (18.x) has no Developer menu, so edit the file directly. This adds the entry, keeps your other servers, and saves a backup (`claude_desktop_config.json.bak`):

```bash
python3 - <<'EOF'
import json, shutil
from pathlib import Path

home = Path.home()
path = home / ".config/Claude/claude_desktop_config.json"
config = json.loads(path.read_text())
shutil.copy2(path, path.with_suffix(".json.bak"))
config.setdefault("mcpServers", {})["lm-ops-cicd"] = {
    "command": str(home / ".local/share/lm-ops/console-venv/bin/python"),
    "args": ["-m", "ops.console.bridge",
             "--url", "http://127.0.0.1:18101/mcp",
             "--key-file", str(home / ".config/lm-ops/operator-console.key"),
             "--name", "lm-ops-cicd"],
    "env": {"PYTHONPATH": str(home / "loan-manager")},
}
path.write_text(json.dumps(config, indent=2) + "\n")
print("Saved. Servers:", ", ".join(config["mcpServers"]))
EOF
```

It prints the servers now in the file, for example `Saved. Servers: filesystem, linkedin, lm-ops-cicd`. The file can hold other servers' credentials, so don't paste it anywhere.

Quit the desktop app completely (Quit from its menu, or Ctrl+Q; closing the window may leave it running) and start it again. The `lm-ops-cicd` connector should list the tools the operator may use (three in item 3; four since item 5, with `analyze_failure`). If it doesn't, its log is `~/.config/Claude/logs/mcp-server-lm-ops-cicd.log`.

Keep this clone on `master` (or a branch that includes `ops/`): the desktop app runs the bridge from it. The console works only while the server runs; after a restart of the laptop, start the server again (step 5) until item 17 makes it a service.

### 7. Try it

Ask the desktop app things like:

- "Using lm-ops-cicd: what happened in the CI runs of PR #2, and why did the first run fail?" It should call `get_pipeline_status` with `pr=2`, then `get_run_logs` for run 49112021791, and report the three failures fixed in item 2 (ruff on migrations, missing `httpx2`, the Next.js advisories).
- "Which images did the latest master run publish?" The digests should match your `docker pull` from item 2: `sha256:3b1ed157...` (backend) and `sha256:04a74ea8...` (frontend).
- Stop the server (Ctrl+C) and ask again. The tools stay listed, and the answer says nothing is running at 127.0.0.1:18101 (`CONSOLE_SERVER_DOWN`). Start it again afterwards.

Every call leaves one line in the audit log (`lmops` shell):

```bash
tail -n 3 ~/.local/state/lm-ops/audit/cicd.jsonl
```

Each line has the time, correlation ID, identity (`operator-console`), tool, arguments, outcome and duration.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `--check`: `UPSTREAM_PERMISSION_DENIED ... isn't installed` | The App isn't installed on the repository: step 1.9. |
| `--check`: `The App doesn't have the permissions` | Set the three read permissions (step 1.5); then accept the new permissions on the installation. |
| `--check`: `UPSTREAM_AUTH_FAILED` | Wrong App ID, or the key belongs to another App. Generate a new key (step 1.8) and repeat step 2. |
| `... is readable by other users; run: chmod 600 ...` | Run that `chmod` as the file's owner. |
| `... is writable by every user` or `... by its group, which has other members` | Another user could change the policy or the identities: run the `chmod` shown, as the file's owner. |
| `identities[0]: key_sha256 must be 64 lowercase hex characters` | The identities file doesn't hold a real hash (a placeholder, or a copy error). Run step 3 again. |
| A tool call returns `PERMISSION_DENIED` | The identity's role doesn't grant that tool. That's access control working; see [access control](access-control.md) to change the policy. |
| `can't open file '.../ops/common/keys.py'` | Step 3 runs from inside your clone: `cd ~/loan-manager` first. |
| Desktop app: `CONSOLE_KEY_REJECTED` | The identities file doesn't hold your key's hash, or the key expired (`keys.py list` shows it). Run step 3 again; the server picks up the change within a second. |
| Desktop app: the connector doesn't appear | JSON syntax in the config, a relative path, or the app wasn't fully restarted. Check `~/.config/Claude/logs/mcp.log`. |

## How the lesson shows up

| Lesson idea | In this server |
|---|---|
| Domain separation | One server for CI/CD only, with its own GitHub App, port and audit log. |
| Capability abstraction | Tools that answer questions or do one whole job (rerun within budget, escalate), not raw API calls. `logs.py` turns a 400-line job log into the failed step, its errors and its last lines. |
| State management | Runs are long-running: `get_pipeline_status` reports queued and running states and suggests when to check again. The write tools (item 5) return run IDs for it. |
| Input validation | Every argument has a schema with limits (`limit` 1-20, SHA format, workflow file names), plus a check of git's branch-name rules. Errors list the bad fields. |
| Structured errors | `ops/common/errors.py`: code, message, suggested fix, whether retrying is safe, correlation ID. |
| Idempotency | Read tools are marked so (`readOnlyHint`, `idempotentHint`). The write tools (item 5) derive their idempotency from what they act on: one rerun per run attempt, one run per commit and workflow, one issue entry per attempt. |
| Graceful degradation | When GitHub fails, cached answers come back marked `stale`; with no cache, the error includes what githubstatus.com reports. If GHCR fails, only the images are marked unknown. The bridge keeps the tool list while the server is down. |
| Transaction safety | Each write is one GitHub call made after a fresh check of the run's state; there's nothing to roll back. It matters for deploys (item 10). |
| Discovery with caching | Each kind of data has its own time-to-live (`TTL` in `service.py`): 20 s for run lists, 10 s for a running run, 10 min for a finished run's jobs, 1 h for a finished job's log. |
| Resource metadata | Results carry status, durations, failed steps, image digests and suggested next calls. |
| Hierarchical discovery | Workflow, then run, then job, then step, then log. |
| Change detection | Cached jobs and logs are keyed by the run's last update, so a run that moved on is fetched again. Events come in item 7. |
| Security-aware discovery | Every identity may read `cicd` (access matrix); item 4 filters tools by role. |
| Performance | Bounded results (`limit`, `max_lines`, at most three jobs of logs), caching, one HTTP client per upstream. |

The server also starts three later lessons in small form: identity keys and an audit line per call (Security and Access Control, completed in item 4), and the bridge's endpoint, timeouts and cached tool list (Client Configuration, completed in items 7 and 16).
