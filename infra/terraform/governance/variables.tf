variable "master_deployment_policy_id" {
  description = "ID of staging-approval's existing `master` deployment branch policy, for its one-time import. Leave unset after that."
  type        = string
  default     = null

  validation {
    condition     = var.master_deployment_policy_id == null || can(regex("^[0-9]+$", var.master_deployment_policy_id))
    error_message = "The policy ID is a number, from: gh api repos/cmalili/loan-manager/environments/staging-approval/deployment-branch-policies"
  }
}
