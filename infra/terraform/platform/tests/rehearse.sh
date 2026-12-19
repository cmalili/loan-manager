#!/usr/bin/env bash
# Rehearses docs/ops/platform.md on a CI runner's own Docker daemon (item 9):
#
#  1. Item 7's hand-made ops store, holding a row of data.
#  2. Move it aside, plan, apply: Terraform imports the volume and runs both
#     databases from password files.
#  3. Check: the data survived; password logins work and wrong ones fail;
#     ports and networks are as designed; no password in any container's
#     environment, the state, the saved plan or Terraform's output.
#  4. A second plan has nothing to do; replacing the ops store container
#     keeps the data and shuts PostgreSQL down cleanly; destroying the
#     volumes is refused (prevent_destroy).
#
# It creates and deletes containers with the real names, so it refuses to
# run anywhere but GitHub Actions.

set -euo pipefail

if [[ "${GITHUB_ACTIONS:-}" != "true" ]]; then
  echo "This rehearsal makes and removes containers named like the real ones; it runs only in GitHub Actions." >&2
  exit 2
fi

config="$(cd "$(dirname "$0")/.." && pwd)"
work="${RUNNER_TEMP:?}/platform-rehearsal"
secrets="$work/secrets"
state="$work/state/platform.tfstate"
client="postgres:16-alpine"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"

rm -rf "$work"
mkdir -p "$work/state"
mkdir -m 700 "$secrets"
(
  umask 077
  python3 -c 'import secrets; print(secrets.token_hex(24))' > "$secrets/ops-store.password"
  python3 -c 'import secrets; print(secrets.token_hex(24))' > "$secrets/staging-db.password"
)
ops_password="$(cat "$secrets/ops-store.password")"
db_password="$(cat "$secrets/staging-db.password")"
export TF_VAR_secrets_dir="$secrets"
export TF_IN_AUTOMATION=1

passed=()
fail() {
  echo "::error::$*"
  exit 1
}
ok() {
  echo "ok: $*"
  passed+=("$*")
}
wait_ready() { # container user database
  # Over TCP, so the image's temporary setup server (socket only) doesn't count.
  for _ in $(seq 60); do
    docker exec "$1" pg_isready -q -h 127.0.0.1 -U "$2" -d "$3" && return 0
    sleep 1
  done
  fail "$1 never became ready"
}
# psql in a throwaway client container; prints the result of one query.
query() { # network host port user database password sql
  docker run --rm --network "$1" -e PGPASSWORD="$6" -e PGCONNECT_TIMEOUT=5 "$client" \
    psql -h "$2" -p "$3" -U "$4" -d "$5" -tAc "$7"
}

echo "::group::1. Item 7's hand-made ops store"
docker run -d --name lmops-ops-store --restart unless-stopped \
  -p 127.0.0.1:15432:5432 \
  -v lmops-ops-store:/var/lib/postgresql/data \
  -e POSTGRES_USER=lmops_ops -e POSTGRES_DB=lmops_ops \
  -e POSTGRES_PASSWORD="$ops_password" \
  "$client"
echo "Pulled $client as $(docker image inspect "$client" --format '{{index .RepoDigests 0}}')"
wait_ready lmops-ops-store lmops_ops lmops_ops
docker exec lmops-ops-store psql -q -U lmops_ops -d lmops_ops -v ON_ERROR_STOP=1 \
  -c "CREATE TABLE rehearsal (note text); INSERT INTO rehearsal VALUES ('made by hand in item 7');"
echo "::endgroup::"

echo "::group::2. Move it aside, plan, apply"
docker stop lmops-ops-store
docker rename lmops-ops-store lmops-ops-store-handmade
cd "$config"
terraform init -input=false -no-color -lockfile=readonly -backend-config="path=$state"
terraform plan -input=false -no-color -out="$work/tfplan" | tee "$work/plan.txt"
grep -q "Plan: 1 to import, 6 to add, 0 to change, 0 to destroy." "$work/plan.txt" ||
  fail "The first plan should import the ops store volume and add 6 resources"
ok "first plan: 1 to import, 6 to add, nothing changed or destroyed"
terraform apply -input=false -no-color "$work/tfplan" | tee "$work/apply.txt"
echo "::endgroup::"

echo "::group::3. Checks"
[[ "$(docker exec lmops-ops-store psql -U lmops_ops -d lmops_ops -tAc 'SELECT note FROM rehearsal')" == "made by hand in item 7" ]] ||
  fail "The ops store lost its data"
ok "the ops store kept its data (imported volume)"

[[ "$(query host 127.0.0.1 15432 lmops_ops lmops_ops "$ops_password" 'SELECT 1')" == "1" ]] ||
  fail "Can't log in to the ops store at 127.0.0.1:15432"
if query host 127.0.0.1 15432 lmops_ops lmops_ops wrong-password 'SELECT 1' 2>/dev/null; then
  fail "The ops store accepted a wrong password"
fi
ok "ops store: the password logs in on 127.0.0.1:15432, a wrong one doesn't"

[[ "$(query lmops-staging postgres 5432 loan_manager loan_manager "$db_password" 'SELECT current_database()')" == "loan_manager" ]] ||
  fail "Can't log in to the staging database as postgres:5432 on lmops-staging"
if query lmops-staging postgres 5432 loan_manager loan_manager wrong-password 'SELECT 1' 2>/dev/null; then
  fail "The staging database accepted a wrong password"
fi
ok "staging database: reachable as postgres:5432 on lmops-staging, with its password only"

[[ "$(docker port lmops-ops-store 5432/tcp)" == "127.0.0.1:15432" ]] ||
  fail "The ops store should listen on 127.0.0.1:15432 only, not: $(docker port lmops-ops-store)"
[[ -z "$(docker port lmops-staging-db)" ]] ||
  fail "The staging database shouldn't publish a port: $(docker port lmops-staging-db)"
ok "ports: ops store on 127.0.0.1:15432 only; staging database not published"

networks() { docker inspect -f '{{range $name, $_ := .NetworkSettings.Networks}}{{$name}} {{end}}' "$1"; }
[[ "$(networks lmops-ops-store)" == "lmops-ops " ]] || fail "ops store networks: $(networks lmops-ops-store)"
[[ "$(networks lmops-staging-db)" == "lmops-staging " ]] || fail "staging database networks: $(networks lmops-staging-db)"
ok "networks: each database on its own network only"

for container in lmops-ops-store lmops-staging-db; do
  if docker inspect -f '{{json .Config.Env}}' "$container" | grep -q 'POSTGRES_PASSWORD='; then
    fail "$container has a password in its environment"
  fi
  [[ "$(docker inspect -f '{{index .Config.Labels "lmops.managed-by"}} {{.HostConfig.RestartPolicy.Name}}' "$container")" == "terraform unless-stopped" ]] ||
    fail "$container should be labelled managed-by=terraform and restart unless-stopped"
done
terraform show -json "$work/tfplan" > "$work/plan.json"
for secret in "$ops_password" "$db_password"; do
  if grep -qF "$secret" "$state" "$work/plan.txt" "$work/plan.json" "$work/apply.txt"; then
    fail "A password leaked into the state, the plan or Terraform's output"
  fi
done
ok "no password in a container's environment, the state, the saved plan or the output"
echo "::endgroup::"

echo "::group::4. Idempotence, replacement, prevent_destroy"
set +e
terraform plan -input=false -no-color -detailed-exitcode > "$work/plan2.txt"
code=$?
set -e
[[ $code -eq 0 ]] || {
  cat "$work/plan2.txt"
  fail "A second plan should have nothing to do (exit $code)"
}
ok "a second plan has nothing to do"

terraform apply -input=false -no-color -auto-approve -replace=docker_container.ops_store > "$work/replace.txt"
[[ "$(docker exec lmops-ops-store psql -U lmops_ops -d lmops_ops -tAc 'SELECT note FROM rehearsal')" == "made by hand in item 7" ]] ||
  fail "Replacing the ops store container lost data"
if docker logs lmops-ops-store 2>&1 | grep -q "not properly shut down"; then
  fail "The old ops store container was killed, not shut down cleanly"
fi
ok "replacing the ops store container keeps the data, after a clean shutdown"

set +e
terraform plan -destroy -input=false -no-color > "$work/destroy.txt" 2>&1
code=$?
set -e
if [[ $code -eq 0 ]] || ! grep -q "prevent_destroy" "$work/destroy.txt"; then
  cat "$work/destroy.txt"
  fail "Destroying the platform should be refused by prevent_destroy"
fi
ok "destroying the volumes is refused (prevent_destroy)"

docker rm lmops-ops-store-handmade > /dev/null
echo "::endgroup::"

{
  echo "### Platform rehearsal (docs/ops/platform.md)"
  echo
  for line in "${passed[@]}"; do echo "- ✅ $line"; done
} >> "$summary"
echo "Rehearsal passed: ${#passed[@]} checks."
