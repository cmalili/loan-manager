#!/usr/bin/env bash
# Copies a Terraform state file into a backups folder next to it before an
# apply (item 9, docs/ops/platform.md), readable only by its owner, and keeps
# the newest 30 copies. The iac server (item 15) runs it before every apply.
#
#   infra/terraform/backup-state.sh ~/.local/state/lm-ops/terraform/platform.tfstate

set -euo pipefail

state="${1:?usage: backup-state.sh <path to the .tfstate file>}"
keep=30

if [[ ! -f "$state" ]]; then
  echo "No state at $state yet, so nothing to back up (the first apply creates it)."
  exit 0
fi

backups="$(dirname "$state")/backups"
mkdir -p "$backups"
chmod 700 "$backups"
copy="$backups/$(basename "$state" .tfstate)-$(date -u +%Y%m%dT%H%M%S.%3NZ).tfstate"
(
  umask 077
  cp -- "$state" "$copy"
)
echo "Backed up $state to $copy"

# Oldest first; leave the newest $keep.
mapfile -t old < <(ls -1tr -- "$backups"/*.tfstate)
if ((${#old[@]} > keep)); then
  rm -f -- "${old[@]:0:${#old[@]}-keep}"
fi
