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
#  5. Monitoring (items 11a and 11b): Prometheus loads the rules and
#     scrapes, the blackbox exporter probes staging's names, node_exporter
#     serves the metric files the exporter writes (and a rewritten file shows
#     at the next scrape), Grafana serves the dashboards to its admin only; a
#     changed rule file replaces Prometheus and keeps its data.
#  6. The iac server (item 15a): its own code finds changes made by hand,
#     plans and applies the fix, and survives replacing the ops store
#     (iac_rehearsal.py). With a read-only GITHUB_TOKEN it also compares the
#     real GitHub settings with the governance configuration.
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
metrics="$work/metrics"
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
  python3 -c 'import secrets; print(secrets.token_hex(16))' > "$secrets/grafana-admin.password"
)
ops_password="$(cat "$secrets/ops-store.password")"
db_password="$(cat "$secrets/staging-db.password")"
grafana_password="$(cat "$secrets/grafana-admin.password")"
export TF_VAR_secrets_dir="$secrets"
# What the metrics exporter writes (item 11b): owner-only, as on the laptop.
mkdir -m 700 "$metrics"
(
  umask 077
  printf '%s\n' '# HELP lmops_ci_master_red rehearsal' '# TYPE lmops_ci_master_red gauge' \
    'lmops_ci_master_red{workflow="ci.yml"} 0' > "$metrics/ci.prom"
  printf '%s\n' '# HELP lmops_delivery_deployment_running rehearsal' \
    '# TYPE lmops_delivery_deployment_running gauge' 'lmops_delivery_deployment_running 0' \
    > "$metrics/delivery.prom"
)
export TF_VAR_metrics_dir="$metrics"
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
grep -q "Plan: 1 to import, 17 to add, 0 to change, 0 to destroy." "$work/plan.txt" ||
  fail "The first plan should import the ops store volume and add 17 resources (6 for the databases, 11 for monitoring)"
ok "first plan: 1 to import, 17 to add, nothing changed or destroyed"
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

for container in lmops-ops-store lmops-staging-db lmops-prometheus lmops-blackbox lmops-grafana lmops-ops-metrics; do
  if docker inspect -f '{{json .Config.Env}}' "$container" | grep -qE 'POSTGRES_PASSWORD=|GF_SECURITY_ADMIN_PASSWORD='; then
    fail "$container has a password in its environment"
  fi
  [[ "$(docker inspect -f '{{index .Config.Labels "lmops.managed-by"}} {{.HostConfig.RestartPolicy.Name}}' "$container")" == "terraform unless-stopped" ]] ||
    fail "$container should be labelled managed-by=terraform and restart unless-stopped"
done
terraform show -json "$work/tfplan" > "$work/plan.json"
for secret in "$ops_password" "$db_password" "$grafana_password"; do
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

echo "::group::5. Monitoring"
prom="http://127.0.0.1:19090"
grafana="http://127.0.0.1:13001"
promql() { # instant query; prints the JSON result list
  curl -fsS --get "$prom/api/v1/query" --data-urlencode "query=$1" |
    python3 -c 'import json, sys; print(json.dumps(json.load(sys.stdin)["data"]["result"]))'
}

curl -fsS "$prom/-/ready" > /dev/null || fail "Prometheus isn't ready on 127.0.0.1:19090"
rules="$(curl -fsS "$prom/api/v1/rules" |
  python3 -c 'import json, sys; print(" ".join(sorted(r["name"] for g in json.load(sys.stdin)["data"]["groups"] for r in g["rules"])))')"
[[ "$rules" == "CIQueueSlow FlaggedPullRequestOpen MasterRed MonitoringTargetDown OpsMetricsStale PipelineSuccessLow PlatformApplyFailed SlowBuilds StagingBackendDown StagingDeployFailed StagingFrontendDown StagingHighErrorRate StagingNotReady StagingRolledBack StagingSlowResponses UnreleasedCommits" ]] ||
  fail "Prometheus loaded these alert rules instead: $rules"
ok "Prometheus is ready and loaded the 16 alert rules"

# Scrapes run every 30 s, each target at its own offset within the interval,
# so wait for each series rather than for any one target.
wait_for() { # wait_for <query> <pattern its JSON result must match>
  for _ in $(seq 30); do
    # shellcheck disable=SC2053 # $2 is a pattern
    [[ "$(promql "$1")" == $2 ]] && return 0
    sleep 5
  done
  return 1
}
wait_for 'sum(up{job=~"prometheus|blackbox|grafana|ops-metrics"})' '*"4"*' ||
  fail "Prometheus doesn't scrape itself, the blackbox exporter, Grafana and node_exporter: $(promql 'up')"
# No backend runs in this rehearsal: its target exists and is down, and the
# probes ran (through the blackbox exporter, over lmops-staging) and failed.
wait_for 'up{job="staging-backend"}' '*"backend:9100"*"0"*' ||
  fail "The staging-backend target should exist and be down here: $(promql 'up{job="staging-backend"}')"
wait_for 'count(probe_success{job="staging-probes"})' '*"2"*' ||
  fail "The blackbox exporter should have probed /ready and /login: $(promql 'probe_success')"
ok "Prometheus scrapes its stack, finds staging's backend down and probes /ready and /login through the blackbox exporter"

# node_exporter reads the files at every scrape: a rewritten file (the
# exporter replaces it whole) shows without restarting anything.
wait_for 'lmops_ci_master_red{job="ops-metrics"}' '*"workflow": "ci.yml"*"0"*' ||
  fail "Prometheus doesn't have the exporter's metrics: $(promql 'lmops_ci_master_red')"
(
  umask 077
  printf '%s\n' '# HELP lmops_ci_master_red rehearsal' '# TYPE lmops_ci_master_red gauge' \
    'lmops_ci_master_red{workflow="ci.yml"} 1' > "$metrics/.ci.prom.tmp"
  mv "$metrics/.ci.prom.tmp" "$metrics/ci.prom"
)
wait_for 'lmops_ci_master_red{job="ops-metrics"}' '*"workflow": "ci.yml"*"1"*' ||
  fail "A rewritten ci.prom didn't reach Prometheus: $(promql 'lmops_ci_master_red')"
[[ "$(promql 'node_textfile_scrape_error{job="ops-metrics"}')" == *'"0"'* ]] ||
  fail "node_exporter couldn't read a metrics file: $(promql 'node_textfile_scrape_error')"
ok "node_exporter serves the owner-only metric files, and a rewritten file reaches Prometheus at the next scrape"

[[ "$(curl -fsS "$grafana/api/health")" == *'"database": "ok"'* || "$(curl -fsS "$grafana/api/health")" == *'"database":"ok"'* ]] ||
  fail "Grafana isn't healthy: $(curl -sS "$grafana/api/health")"
[[ "$(curl -s -o /dev/null -w '%{http_code}' "$grafana/api/search")" == "401" ]] ||
  fail "Grafana answered without a login"
wrong_password="$(python3 -c 'import secrets; print(secrets.token_hex(8))')"
[[ "$(curl -s -o /dev/null -w '%{http_code}' -u "admin:$wrong_password" "$grafana/api/search")" == "401" ]] ||
  fail "Grafana accepted a wrong password"
dashboards="$(curl -fsS -u "admin:$grafana_password" "$grafana/api/search?type=dash-db")"
for uid in lm-ops-staging lm-ops-pipeline lm-ops-delivery lm-ops-repo; do
  [[ "$dashboards" == *"\"uid\":\"$uid\""* ]] ||
    fail "Grafana doesn't list the provisioned dashboard $uid: $dashboards"
done
[[ "$(curl -fsS -u "admin:$grafana_password" "$grafana/api/datasources/uid/prometheus/health")" == *'"status":"OK"'* ]] ||
  fail "Grafana can't query Prometheus: $(curl -sS -u "admin:$grafana_password" "$grafana/api/datasources/uid/prometheus/health")"
ok "Grafana: the admin password logs in, no login or a wrong one doesn't; the Staging, Pipeline, Delivery and Repository dashboards and the Prometheus datasource work"

[[ "$(docker port lmops-prometheus 9090/tcp)" == "127.0.0.1:19090" && "$(docker port lmops-grafana 3000/tcp)" == "127.0.0.1:13001" && -z "$(docker port lmops-blackbox)" && -z "$(docker port lmops-ops-metrics)" ]] ||
  fail "Ports: Prometheus and Grafana on 127.0.0.1 only, the blackbox exporter and node_exporter not published"
[[ "$(networks lmops-prometheus)" == "lmops-monitoring lmops-staging " && "$(networks lmops-blackbox)" == "lmops-monitoring lmops-staging " && "$(networks lmops-grafana)" == "lmops-monitoring " && "$(networks lmops-ops-metrics)" == "lmops-monitoring " ]] ||
  fail "Networks: prometheus $(networks lmops-prometheus); blackbox $(networks lmops-blackbox); grafana $(networks lmops-grafana); ops-metrics $(networks lmops-ops-metrics)"
ok "ports and networks: Prometheus and Grafana on 127.0.0.1 only; Grafana and node_exporter not on staging's network"

# A rule change replaces Prometheus (the config-hash label); the data stays.
samples() { # how many times Prometheus has scraped itself, in the last 30 minutes
  promql 'count_over_time(up{job="prometheus"}[30m])' |
    python3 -c 'import json, sys; r = json.load(sys.stdin); print(int(r[0]["value"][1]) if r else 0)'
}
kept="$(samples)"
before="$(docker inspect -f '{{.Id}}' lmops-prometheus)"
echo "# rehearsal" >> "$config/../../monitoring/prometheus/rules/staging.yml"
terraform plan -input=false -no-color > "$work/plan3.txt"
grep -q "docker_container.prometheus must be replaced" "$work/plan3.txt" ||
  fail "A changed rule file should replace the Prometheus container"
grep -q "Plan: 1 to add, 0 to change, 1 to destroy." "$work/plan3.txt" ||
  fail "Only Prometheus should be replaced: $(grep '^Plan:' "$work/plan3.txt")"
terraform apply -input=false -no-color -auto-approve > "$work/apply3.txt"
[[ "$(docker inspect -f '{{.Id}}' lmops-prometheus)" != "$before" ]] || fail "Prometheus wasn't replaced"
curl -fsS "$prom/-/ready" > /dev/null || fail "The new Prometheus isn't ready"
(( kept >= 1 && $(samples) >= kept )) ||
  fail "The new Prometheus lost the old samples: $kept before, $(samples) after"
ok "a changed rule file replaces Prometheus, which keeps its data"
echo "::endgroup::"

echo "::group::6. The iac server"
root="$(cd "$config/../../.." && pwd)"
terraform -chdir="$root/infra/terraform/governance" init -input=false -no-color -reconfigure \
  -lockfile=readonly -backend-config="path=$work/state/governance-compare.tfstate" > /dev/null
(
  cd "$root"
  REHEARSAL_STATE="$state" REHEARSAL_PASSED="$work/iac-passed.txt" PYTHONPATH="$root" \
    python infra/terraform/platform/tests/iac_rehearsal.py
)
while IFS= read -r line; do passed+=("$line"); done < "$work/iac-passed.txt"
echo "::endgroup::"

{
  echo "### Platform rehearsal (docs/ops/platform.md)"
  echo
  for line in "${passed[@]}"; do echo "- ✅ $line"; done
} >> "$summary"
echo "Rehearsal passed: ${#passed[@]} checks."
