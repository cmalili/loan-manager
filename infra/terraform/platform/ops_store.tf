# The ops store (item 7): event queue, freeze switch, write budgets, approvals.
#
# Item 7 made it by hand (docker run, docs/ops/events.md). Terraform takes
# over its volume as it is (import) and runs a new container on that volume.
# The hand-made container isn't imported: it carries the password in its
# environment, and importing it would copy the password into the state and
# print it in the plan. docs/ops/platform.md moves it aside before the apply.

resource "docker_network" "ops" {
  name   = "lmops-ops"
  driver = "bridge"

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

import {
  to = docker_volume.ops_store
  id = "lmops-ops-store"
}

resource "docker_volume" "ops_store" {
  name = "lmops-ops-store"

  # The data. A change that would replace the volume stops the plan instead.
  lifecycle {
    prevent_destroy = true
  }
}

resource "docker_container" "ops_store" {
  name    = "lmops-ops-store"
  image   = docker_image.postgres.image_id
  restart = "unless-stopped"

  env = [
    "POSTGRES_USER=lmops_ops",
    "POSTGRES_DB=lmops_ops",
    "POSTGRES_PASSWORD_FILE=${local.password_mount}",
  ]

  # The ops servers, agents and CLIs connect from the host, as before.
  ports {
    internal = 5432
    external = 15432
    ip       = "127.0.0.1"
  }

  networks_advanced {
    name = docker_network.ops.name
  }

  mounts {
    type   = "volume"
    source = docker_volume.ops_store.name
    target = "/var/lib/postgresql/data"
  }

  mounts {
    type      = "bind"
    source    = "${local.secrets_dir}/ops-store.password"
    target    = local.password_mount
    read_only = true
  }

  # Over TCP: while the image creates a new database it runs a temporary
  # server on the Unix socket only, which then shuts down.
  healthcheck {
    test     = ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U lmops_ops -d lmops_ops"]
    interval = "5s"
    timeout  = "5s"
    retries  = 10
  }

  # Terraform waits until PostgreSQL answers, and a replacement stops the old
  # container cleanly (PostgreSQL's fast shutdown) instead of killing it.
  wait                  = true
  wait_timeout          = 120
  stop_timeout          = 60
  destroy_grace_seconds = 60

  log_driver = "json-file"
  log_opts = {
    "max-size" = "10m"
    "max-file" = "3"
  }

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }

  lifecycle {
    precondition {
      condition     = fileexists("${local.secrets_dir}/ops-store.password")
      error_message = "The ops store password file is missing: ${local.secrets_dir}/ops-store.password (item 7 made it; docs/ops/platform.md)."
    }
  }
}
