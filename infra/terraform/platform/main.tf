locals {
  secrets_dir = var.secrets_dir != "" ? var.secrets_dir : pathexpand("~/.config/lm-ops")
  metrics_dir = var.metrics_dir != "" ? var.metrics_dir : pathexpand("~/.local/state/lm-ops/metrics")

  # Containers and networks Terraform owns carry these labels; the containers
  # server (item 10) leaves anything labelled managed-by=terraform alone.
  labels = {
    "lmops.managed-by" = "terraform"
    "lmops.config"     = "infra/terraform/platform"
  }

  # Inside each database container, the password file is mounted here. The
  # official image reads it once, when it creates an empty database, so the
  # password never appears in the container's environment, in `docker
  # inspect`, in Terraform's state or in a plan.
  password_mount = "/run/secrets/postgres-password"
}

resource "docker_image" "postgres" {
  name = var.postgres_image

  # Several containers use it, and an old image may still be running while
  # its replacement starts.
  keep_locally = true
}
