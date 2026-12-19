# The rules that govern the agents (item 9, docs/ops/platform.md): the merge
# gate on master and the staging-approval environment.
#
# Only Christopher applies this, from his own account with his own GitHub
# sign-in. Agents never hold a credential that could change these settings;
# from item 15 they only compare them with this file (drift).

terraform {
  required_version = "~> 1.17.0"

  required_providers {
    github = {
      source  = "integrations/github"
      version = "6.13.0"
    }
  }

  # State stays in Christopher's account, set once with
  #   terraform init -backend-config="path=$HOME/.local/state/loan-manager-governance/terraform.tfstate"
  backend "local" {}
}

# Signs in with Christopher's GitHub CLI login (`gh auth token`), so no token
# is written anywhere.
provider "github" {
  owner = "cmalili"
}
