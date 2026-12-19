# Staging's database. The backend and frontend arrive with the containers
# server in item 10 and join this network; they reach the database as
# `postgres:5432`, the name production uses (docker-compose.production.yml).
# Staging holds fake data only (design section 7).

resource "docker_network" "staging" {
  name   = "lmops-staging"
  driver = "bridge"

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

resource "docker_volume" "staging_db" {
  name = "lmops-staging-db"

  lifecycle {
    prevent_destroy = true
  }
}

resource "docker_container" "staging_db" {
  name    = "lmops-staging-db"
  image   = docker_image.postgres.image_id
  restart = "unless-stopped"

  env = [
    "POSTGRES_USER=loan_manager",
    "POSTGRES_DB=loan_manager",
    "POSTGRES_PASSWORD_FILE=${local.password_mount}",
  ]

  # No published port: only containers on lmops-staging reach it. For a look
  # inside: docker exec -it lmops-staging-db psql -U loan_manager loan_manager
  networks_advanced {
    name    = docker_network.staging.name
    aliases = ["postgres"]
  }

  mounts {
    type   = "volume"
    source = docker_volume.staging_db.name
    target = "/var/lib/postgresql/data"
  }

  mounts {
    type      = "bind"
    source    = "${local.secrets_dir}/staging-db.password"
    target    = local.password_mount
    read_only = true
  }

  # Over TCP: while the image creates a new database it runs a temporary
  # server on the Unix socket only, which then shuts down.
  healthcheck {
    test     = ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U loan_manager -d loan_manager"]
    interval = "5s"
    timeout  = "5s"
    retries  = 10
  }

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
      condition     = fileexists("${local.secrets_dir}/staging-db.password")
      error_message = "Create the staging database password first: ${local.secrets_dir}/staging-db.password (docs/ops/platform.md)."
    }
  }
}
