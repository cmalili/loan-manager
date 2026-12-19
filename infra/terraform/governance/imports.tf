# Christopher made these settings by hand (items 6 and 8). Terraform adopts
# them as they are: the first plan reads them and should show only imports,
# nothing to add, change or destroy.

import {
  to = github_repository_ruleset.master_gate
  id = "loan-manager:29433805"
}

import {
  to = github_repository_environment.staging_approval
  id = "loan-manager:staging-approval"
}

# GitHub numbers deployment policies, and the number isn't visible in the
# settings page, so it comes in a variable for the first plan only
# (docs/ops/platform.md). Without it, nothing is imported here.
import {
  for_each = var.master_deployment_policy_id == null ? toset([]) : toset([var.master_deployment_policy_id])
  to       = github_repository_environment_deployment_policy.master
  id       = "loan-manager:staging-approval:${each.value}"
}
