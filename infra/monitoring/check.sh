#!/usr/bin/env bash
# Checks infra/monitoring with the tools inside the pinned images (items 11a, 11b):
#
#  - promtool check config: prometheus.yml and every rule file it loads;
#  - promtool test rules: the alert rules' unit tests (prometheus/tests/*_test.yml);
#  - blackbox_exporter --config.check: blackbox.yml;
#  - each Grafana dashboard parses, has a uid, and queries only the
#    provisioned Prometheus datasource.
#
# Needs Docker. CI runs it in the Terraform job; it changes nothing.

set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
variables="$here/../terraform/platform/variables.tf"

pinned() { # the image Terraform runs, from variables.tf
  grep -o "$1:v[0-9.]*@sha256:[0-9a-f]\{64\}" "$variables" | head -1
}
prometheus_image="$(pinned prom/prometheus)"
blackbox_image="$(pinned prom/blackbox-exporter)"
if [[ -z "$prometheus_image" || -z "$blackbox_image" ]]; then
  echo "No pinned Prometheus or blackbox image found in $variables" >&2
  exit 1
fi

promtool() {
  docker run --rm -v "$here/prometheus:/etc/prometheus:ro" -w /etc/prometheus \
    --entrypoint promtool "$prometheus_image" "$@"
}

echo "== promtool check config ($prometheus_image)"
promtool check config prometheus.yml

echo "== promtool test rules"
tests=()
for file in "$here"/prometheus/tests/*_test.yml; do
  tests+=("tests/$(basename "$file")")
done
promtool test rules "${tests[@]}"

echo "== blackbox_exporter --config.check ($blackbox_image)"
docker run --rm -v "$here/blackbox:/etc/blackbox_exporter:ro" "$blackbox_image" \
  --config.file=/etc/blackbox_exporter/blackbox.yml --config.check

echo "== Grafana dashboards"
python3 - "$here/grafana/dashboards" <<'PY'
import json
import pathlib
import sys

def panels(items):
    for panel in items:
        yield panel
        yield from panels(panel.get("panels", []))

problems = []
files = sorted(pathlib.Path(sys.argv[1]).glob("*.json"))
for path in files:
    dashboard = json.loads(path.read_text())
    if not dashboard.get("uid") or not dashboard.get("title"):
        problems.append(f"{path.name}: needs a uid and a title")
    for panel in panels(dashboard.get("panels", [])):
        if panel.get("type") == "row":
            continue
        sources = [panel.get("datasource")] + [t.get("datasource") for t in panel.get("targets", [])]
        for source in sources:
            if source != {"type": "prometheus", "uid": "prometheus"}:
                problems.append(f"{path.name}: panel {panel.get('title')!r} uses {source!r}")
        if not panel.get("targets"):
            problems.append(f"{path.name}: panel {panel.get('title')!r} has no query")
if not files:
    problems.append("no dashboards found")
for problem in problems:
    print(problem)
if problems:
    sys.exit(1)
print(f"{len(files)} dashboard(s) OK")
PY
