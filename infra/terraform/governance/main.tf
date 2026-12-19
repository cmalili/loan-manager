locals {
  repository = "loan-manager"

  # GitHub Actions' App ID: the required checks must come from Actions, so no
  # other App or commit status can satisfy them.
  github_actions_app_id = 15368

  # cmalili, the only approver (design section 5.4).
  approver_user_id = 136194734
}

# The merge gate (item 6, docs/ops/pr-review.md): master can't be deleted or
# force-pushed, and a change reaches it only when the scanners pass and no
# ai-flagged label is on its pull request. Nobody bypasses it.
resource "github_repository_ruleset" "master_gate" {
  name        = "master gate"
  repository  = local.repository
  target      = "branch"
  enforcement = "active"

  conditions {
    ref_name {
      include = ["~DEFAULT_BRANCH"]
      exclude = []
    }
  }

  rules {
    deletion         = true
    non_fast_forward = true

    required_status_checks {
      strict_required_status_checks_policy = false
      do_not_enforce_on_create             = false

      required_check {
        context        = "Security scanners"
        integration_id = local.github_actions_app_id
      }

      required_check {
        context        = "No ai-flagged label"
        integration_id = local.github_actions_app_id
      }
    }
  }
}

# Where Christopher approves (item 8, docs/ops/approvals.md): only he can
# approve, admins can't skip the review, and only runs from master count.
resource "github_repository_environment" "staging_approval" {
  repository          = local.repository
  environment         = "staging-approval"
  wait_timer          = 0
  can_admins_bypass   = false
  prevent_self_review = false

  reviewers {
    users = [local.approver_user_id]
  }

  deployment_branch_policy {
    protected_branches     = false
    custom_branch_policies = true
  }
}

resource "github_repository_environment_deployment_policy" "master" {
  repository     = local.repository
  environment    = github_repository_environment.staging_approval.environment
  branch_pattern = "master"
}
