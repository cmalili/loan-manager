# The staging platform under lmops's rootless Docker (item 9, docs/ops/platform.md).
#
# Agents may plan this configuration; applying it needs Christopher's approval
# (item 15). GitHub settings live in ../governance, which only Christopher
# applies.

terraform {
  required_version = "~> 1.17.0"

  required_providers {
    docker = {
      source  = "kreuzwerker/docker"
      version = "4.7.0"
    }
  }

  # State stays outside the repository, in lmops's account, set once with
  #   terraform init -backend-config="path=$HOME/.local/state/lm-ops/terraform/platform.tfstate"
  # The local backend locks the state file while Terraform runs.
  backend "local" {}
}

# The Docker daemon comes from DOCKER_HOST: lmops's rootless daemon on the
# laptop (docs/ops/lmops-setup.md), the runner's own daemon in CI.
provider "docker" {}
