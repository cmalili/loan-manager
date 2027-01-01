# Staging platform as code (item 9)

Two Terraform configurations under `infra/terraform` describe what runs for the ops layer and the rules that govern it:

- **`platform`**: what lmops's rootless Docker runs: the ops store (item 7) and staging's database, their networks and volumes. Applied as `lmops`; from item 15 the deployment agent plans it through the `iac` server, and every apply needs Christopher's approval.
- **`governance`**: the GitHub settings that hold the agents in: the `master gate` ruleset (item 6) and the `staging-approval` environment (item 8). Only Christopher applies it, from his own account.

Lesson: Infrastructure as Code with MCP Integration (declarative configuration, state, plan and apply, importing what exists, protecting data, testing). Design: [section 4.6](design.md#46-iac-configuration-management), decisions D9 and D34 to D37.

## What's managed

| Configuration | Resources | Applied by | State |
|---|---|---|---|
| `platform` | Network `lmops-ops`; volume `lmops-ops-store` (imported); container `lmops-ops-store` on 127.0.0.1:15432; network `lmops-staging`; volume `lmops-staging-db`; container `lmops-staging-db` (no published port; `postgres:5432` on `lmops-staging`); image `postgres:16-alpine`; and from item 11a, network `lmops-monitoring`, volumes `lmops-prometheus-data` (protected) and `lmops-grafana-data`, containers `lmops-prometheus` (127.0.0.1:19090), `lmops-blackbox` (no published port) and `lmops-grafana` (127.0.0.1:13001), and their three images ([`monitoring.md`](monitoring.md)); from item 11b, container `lmops-ops-metrics` (node_exporter, no published port) and its image ([`pipeline-metrics.md`](pipeline-metrics.md)) | `lmops`: through the `iac` server with an approval ([`iac-server.md`](iac-server.md), item 15a), or by hand | `~lmops/.local/state/lm-ops/terraform/platform.tfstate` |
| `governance` | Ruleset `master gate`; environment `staging-approval`; its deployment branch policy `master` (all three imported) | Christopher only | `~cmalili/.local/state/loan-manager-governance/terraform.tfstate` |

The backend and frontend aren't here: the `containers` server deploys them (item 10a, [`containers.md`](containers.md)) onto `lmops-staging`, and leaves anything labelled `lmops.managed-by=terraform` alone. Prometheus, the blackbox exporter and Grafana joined `platform` in item 11a; their configuration lives in `infra/monitoring/` and is mounted read-only ([`monitoring.md`](monitoring.md)).

**Passwords never reach Terraform** (D34). Each database container mounts its password file (`~/.config/lm-ops/ops-store.password`, `staging-db.password`, mode 0600) read-only at `/run/secrets/postgres-password`, and the image reads it only when it creates an empty database (`POSTGRES_PASSWORD_FILE`). Terraform checks that the file exists and never opens it, so no password is in a container's environment, `docker inspect`, the state, a plan or CI's logs. CI checks all of these on every pull request.

**Data can't be destroyed by a plan.** Both volumes have `prevent_destroy`: a change that would replace or delete one stops the plan with an error. Containers are disposable: replacing one (for example, a new image) waits up to 60 seconds for PostgreSQL's clean shutdown, and the data stays in the volume.

**The ops store moves under Terraform** (D35). Its volume is imported as it is. Its hand-made container isn't, because its environment holds the password, and an import would copy that into the state and print it in the plan. The steps below stop it, apply (Terraform starts a new container on the same volume), check, and only then remove it.

**State** (D36) lives outside the repository, in the account that applies it. Terraform's local backend locks the state file while it runs, and `infra/terraform/backup-state.sh` keeps the 30 most recent copies, readable only by their owner, before each apply. Provider versions are pinned, with their checksums in each folder's `.terraform.lock.hcl`: Terraform 1.17.3, `kreuzwerker/docker` 4.7.0, `integrations/github` 6.13.0.

**Tested on every pull request** (D37). The CI job "Terraform checks and platform rehearsal" checks formatting and validates both configurations against their lock files. Then it runs `infra/terraform/platform/tests/rehearse.sh` on the runner's own Docker. The script recreates item 7's hand-made ops store with a row of data and follows the steps below. Then it checks: the row survived; password logins work and wrong ones fail; ports and networks are as designed; no password leaked; a second plan has nothing to do; replacing the ops store container keeps the data after a clean shutdown; destroying is refused. Governance is validated in CI and, since item 15a, compared with the real settings using a read-only token: no credential that could change GitHub settings ever reaches it.

## Set it up

### A. Terraform (once, in your own terminal; needs sudo)

1. HashiCorp's package key:
   ```bash
   wget -O - https://apt.releases.hashicorp.com/gpg | sudo gpg --dearmor -o /usr/share/keyrings/hashicorp-archive-keyring.gpg
   gpg --no-default-keyring --keyring /usr/share/keyrings/hashicorp-archive-keyring.gpg --fingerprint
   ```
   The fingerprint must be `D55C 0D1A C78A 8D81 26CB 631C FC9C A96A CA02 6560`, the Linux package key HashiCorp has used since September 10, 2026 (https://www.hashicorp.com/trust/security). If it isn't, stop.
2. The repository and Terraform 1.17.3, held at that version so routine upgrades don't move it ahead of CI:
   ```bash
   echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] https://apt.releases.hashicorp.com $(grep -oP '(?<=UBUNTU_CODENAME=).*' /etc/os-release || lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/hashicorp.list
   sudo apt update
   sudo apt install terraform=1.17.3-1
   sudo apt-mark hold terraform
   terraform version
   ```
   `terraform version` prints `Terraform v1.17.3`. If apt can't find `1.17.3-1`, `apt-cache madison terraform | head -3` shows the exact name of the 1.17.3 package.

### B. The platform (as `lmops`)

1. Open an `lmops` shell (paste this line on its own), then update:
   ```bash
   sudo machinectl shell lmops@
   ```
   ```bash
   cd ~/loan-manager
   git pull --ff-only
   ```
2. The staging database's password, readable only by `lmops`:
   ```bash
   (umask 077; python3 -c "import secrets; print(secrets.token_hex(24))" > ~/.config/lm-ops/staging-db.password)
   ls -l ~/.config/lm-ops/*.password
   ```
   Both files show `-rw-------`.
3. Initialise, with the state outside the repository:
   ```bash
   mkdir -p -m 700 ~/.local/state/lm-ops/terraform
   terraform -chdir=infra/terraform/platform init -backend-config="path=$HOME/.local/state/lm-ops/terraform/platform.tfstate"
   ```
   It ends with `Terraform has been successfully initialized!`
4. **Plan** (first half of screenshot 2):
   ```bash
   terraform -chdir=infra/terraform/platform plan -out=item9.tfplan
   ```
   The last line must be `Plan: 1 to import, 6 to add, 0 to change, 0 to destroy.` If it says anything else, stop and send it to me.
5. Freeze writes while the ops store moves (it holds the freeze switch, the queue and the approvals):
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events freeze on --reason "item 9: moving the ops store under Terraform"
   ```
6. Move the hand-made container aside (its data is in the volume, which stays):
   ```bash
   docker stop lmops-ops-store
   docker rename lmops-ops-store lmops-ops-store-handmade
   ```
7. **Apply** exactly the plan you saw:
   ```bash
   infra/terraform/backup-state.sh ~/.local/state/lm-ops/terraform/platform.tfstate
   terraform -chdir=infra/terraform/platform apply item9.tfplan
   ```
   The backup script says there's nothing to back up yet. The apply ends with `Apply complete! Resources: 1 imported, 6 added, 0 changed, 0 destroyed.`
8. Check:
   ```bash
   docker ps --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
   ~/.local/share/lm-ops/venv/bin/python -m ops.events freeze status
   ```
   Both databases are `Up ... (healthy)`; `lmops-ops-store` on `127.0.0.1:15432->5432/tcp`, `lmops-staging-db` on `5432/tcp` only (not published). The freeze switch is still on, with your reason: the data came along in the volume.
9. Lift the freeze, and confirm Terraform has nothing left to do:
   ```bash
   ~/.local/share/lm-ops/venv/bin/python -m ops.events freeze off
   terraform -chdir=infra/terraform/platform plan
   ```
   `No changes. Your infrastructure matches the configuration.`
10. Remove the old container:
    ```bash
    docker rm lmops-ops-store-handmade
    ```

The servers, receiver and dispatcher open a new connection for each operation, so none needs a restart.

**If step 7 fails**, put the old container back and send me the error:

```bash
docker rm -f lmops-ops-store 2>/dev/null
docker rename lmops-ops-store-handmade lmops-ops-store
docker start lmops-ops-store
```

`docker rm` removes only the new container; the volume and its data stay.

### C. Governance (in your own terminal, as yourself)

1. Update your clone and check you're signed in to GitHub (Terraform uses that sign-in):
   ```bash
   cd ~/loan-manager && git pull --ff-only
   gh auth status
   ```
   It says `Logged in to github.com account cmalili`.
2. Initialise, with the state in your own account:
   ```bash
   mkdir -p -m 700 ~/.local/state/loan-manager-governance
   terraform -chdir=infra/terraform/governance init -backend-config="path=$HOME/.local/state/loan-manager-governance/terraform.tfstate"
   ```
3. The `master` deployment policy's number (GitHub doesn't show it on the settings page):
   ```bash
   POLICY_ID=$(gh api repos/cmalili/loan-manager/environments/staging-approval/deployment-branch-policies --jq '.branch_policies[] | select(.name == "master") | .id')
   echo "$POLICY_ID"
   ```
   A number.
4. **Plan the import** (second half of screenshot 2):
   ```bash
   terraform -chdir=infra/terraform/governance plan -var "master_deployment_policy_id=$POLICY_ID" -out=import.tfplan
   ```
   The last line must be `Plan: 3 to import, 0 to add, 0 to change, 0 to destroy.` Anything to add or change means a setting differs from the configuration: stop and send me the plan. We fix the configuration, not GitHub.
5. **Import**:
   ```bash
   infra/terraform/backup-state.sh ~/.local/state/loan-manager-governance/terraform.tfstate
   terraform -chdir=infra/terraform/governance apply import.tfplan
   ```
   `Apply complete! Resources: 3 imported, 0 added, 0 changed, 0 destroyed.` Nothing in GitHub changed: Terraform now knows these settings.
6. Confirm, without the variable:
   ```bash
   terraform -chdir=infra/terraform/governance plan
   ```
   `No changes. Your infrastructure matches the configuration.`

## Day to day

- **A platform change** goes through a pull request (CI rehearses it). After merging, as `lmops`: `git pull --ff-only`, then plan with `-out`, back up the state, apply the saved plan. Since item 15a the `iac` server does this, and the apply waits for Christopher's approval of that plan's hash ([`iac-server.md`](iac-server.md)).
- **A PostgreSQL 16 update**: pin the new digest in `infra/terraform/platform/variables.tf` (`postgres_image`). The plan replaces both containers; data stays. A new major version is refused by the variable's check: it needs a dump and restore (item 18).
- **A governance change** goes through a pull request too, then Christopher plans and applies it from his clone.
- **A provider upgrade**: change the version, then in CI the "Provider lock files" step prints the new lock file to commit.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `The ops store password file is missing` or `Create the staging database password first` | Step B2, as `lmops` |
| `Error: Instance cannot be destroyed` | A change would replace a volume, and `prevent_destroy` stopped it. Look at what changed; data volumes are never replaced by a plan |
| `Conflict. The container name "/lmops-ops-store" is already in use` | Step B6 wasn't done: stop and rename the hand-made container, then plan again |
| `Error acquiring the state lock` | Another Terraform run is going on. If none is, `terraform -chdir=... force-unlock <ID>` with the ID from the message |
| `Cannot connect to the Docker daemon` | Run it as `lmops`, whose shell sets `DOCKER_HOST` to the rootless daemon |
| Governance: `401 Bad credentials` or `403` | `gh auth status`; sign in again with `gh auth login` |
| Governance plan shows changes | Send me the plan; the configuration is adjusted to what you set by hand |

## How this maps to the lesson

| Lesson topic (Infrastructure as Code with MCP Integration) | Here |
|---|---|
| Declarative configuration | Two configurations; every database, network and volume, and every setting that governs the agents, in a file under review |
| State, locking, backups | Local state outside the repository, locked while Terraform runs, 30 backups before applies |
| Plan, then apply what was planned | Saved plans (`-out`), applied as saved |
| Importing existing infrastructure | The ops store's volume; the ruleset, environment and deployment policy |
| Protecting stateful resources | `prevent_destroy`; passwords as files outside the state; clean shutdown on replacement |
| Separating who can change what | `platform` for agents (with approval from item 15); `governance` for Christopher only (D9) |
| Testing infrastructure code | The CI rehearsal on a throwaway Docker |
| MCP integration | Item 15: the `iac` server's `plan_changes`, `apply_changes` (approval bound to the plan's hash) and `check_drift` |

## Limits

- The state and its backups are on the laptop's disk; item 18 adds copies kept elsewhere.
- Governance drift (a setting changed by hand) isn't detected automatically until item 15.
- The configuration targets lmops's daemon only; Christopher's own Docker (n8n) is untouched.
