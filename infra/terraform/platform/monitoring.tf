# Monitoring (item 11a, docs/ops/monitoring.md): Prometheus scrapes staging's
# backend and probes staging through the blackbox exporter; Grafana shows the
# dashboards. Their configuration lives in infra/monitoring, mounted read-only.
#
# Containers can't reach the host's 127.0.0.1 under rootless Docker, so
# everything Prometheus scrapes runs in a container on one of its networks.
# Only Prometheus and Grafana publish a port, on 127.0.0.1.

locals {
  monitoring_dir = abspath("${path.module}/../../monitoring")

  # A change to any configuration file changes this label, which replaces the
  # container: Prometheus and the blackbox exporter read their files at start.
  # Grafana reloads dashboards by itself; a datasource change needs a restart.
  config_hash = {
    for name in ["prometheus", "blackbox", "grafana"] : name => sha256(join("", [
      for file in sort(fileset("${local.monitoring_dir}/${name}", "**")) :
      filesha256("${local.monitoring_dir}/${name}/${file}")
    ]))
  }
}

resource "docker_network" "monitoring" {
  name   = "lmops-monitoring"
  driver = "bridge"

  dynamic "labels" {
    for_each = local.labels
    content {
      label = labels.key
      value = labels.value
    }
  }
}

resource "docker_volume" "prometheus" {
  name = "lmops-prometheus-data"

  # 30 days of history: the trends the dashboards and DORA metrics need.
  lifecycle {
    prevent_destroy = true
  }
}

resource "docker_volume" "grafana" {
  # Grafana's own database (users, sessions). Dashboards and the datasource
  # come from the repository, so losing it costs only the admin login.
  name = "lmops-grafana-data"
}

resource "docker_image" "prometheus" {
  name         = var.prometheus_image
  keep_locally = true
}

resource "docker_image" "blackbox" {
  name         = var.blackbox_image
  keep_locally = true
}

resource "docker_image" "node_exporter" {
  name         = var.node_exporter_image
  keep_locally = true
}

resource "docker_image" "grafana" {
  name         = var.grafana_image
  keep_locally = true
}

resource "docker_container" "prometheus" {
  name    = "lmops-prometheus"
  image   = docker_image.prometheus.image_id
  restart = "unless-stopped"

  # No lifecycle or admin API: nothing can reload, delete or snapshot over HTTP.
  command = [
    "--config.file=/etc/prometheus/prometheus.yml",
    "--storage.tsdb.path=/prometheus",
    "--storage.tsdb.retention.time=30d",
  ]

  # For Christopher's browser and the monitoring server (item 12), from the host.
  ports {
    internal = 9090
    external = 19090
    ip       = "127.0.0.1"
  }

  networks_advanced {
    name    = docker_network.monitoring.name
    aliases = ["prometheus"]
  }

  # To scrape backend:9100; the probes go through the blackbox exporter.
  networks_advanced {
    name = docker_network.staging.name
  }

  mounts {
    type   = "volume"
    source = docker_volume.prometheus.name
    target = "/prometheus"
  }

  mounts {
    type      = "bind"
    source    = "${local.monitoring_dir}/prometheus"
    target    = "/etc/prometheus"
    read_only = true
  }

  healthcheck {
    test     = ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:9090/-/ready"]
    interval = "10s"
    timeout  = "5s"
    retries  = 12
  }

  wait                  = true
  wait_timeout          = 120
  stop_timeout          = 30
  destroy_grace_seconds = 30

  log_driver = "json-file"
  log_opts = {
    "max-size" = "10m"
    "max-file" = "3"
  }

  dynamic "labels" {
    for_each = merge(local.labels, { "lmops.config-hash" = local.config_hash.prometheus })
    content {
      label = labels.key
      value = labels.value
    }
  }
}

resource "docker_container" "blackbox" {
  name    = "lmops-blackbox"
  image   = docker_image.blackbox.image_id
  restart = "unless-stopped"
  command = ["--config.file=/etc/blackbox_exporter/blackbox.yml"]

  # No published port: only Prometheus asks it for probes.
  networks_advanced {
    name    = docker_network.monitoring.name
    aliases = ["blackbox"]
  }

  networks_advanced {
    name = docker_network.staging.name
  }

  mounts {
    type      = "bind"
    source    = "${local.monitoring_dir}/blackbox"
    target    = "/etc/blackbox_exporter"
    read_only = true
  }

  healthcheck {
    test     = ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:9115/-/healthy"]
    interval = "10s"
    timeout  = "5s"
    retries  = 6
  }

  wait         = true
  wait_timeout = 60

  log_driver = "json-file"
  log_opts = {
    "max-size" = "10m"
    "max-file" = "3"
  }

  dynamic "labels" {
    for_each = merge(local.labels, { "lmops.config-hash" = local.config_hash.blackbox })
    content {
      label = labels.key
      value = labels.value
    }
  }
}

resource "docker_container" "grafana" {
  name    = "lmops-grafana"
  image   = docker_image.grafana.image_id
  restart = "unless-stopped"

  # The admin password file is lmops's, mode 0600. Under rootless Docker, root
  # in the container is lmops on the host, so it can read the file; Grafana's
  # usual user (472) maps to an unrelated host account and couldn't.
  user = "0:0"

  env = [
    "GF_SECURITY_ADMIN_USER=admin",
    "GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/grafana-admin-password",
    "GF_USERS_ALLOW_SIGN_UP=false",
    "GF_AUTH_ANONYMOUS_ENABLED=false",
    # Nothing calls out to grafana.com: no update checks, plugin installs,
    # usage reports, news or external snapshots.
    "GF_ANALYTICS_REPORTING_ENABLED=false",
    "GF_ANALYTICS_CHECK_FOR_UPDATES=false",
    "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES=false",
    "GF_PLUGINS_PREINSTALL_DISABLED=true",
    "GF_PLUGINS_PLUGIN_ADMIN_ENABLED=false",
    "GF_NEWS_NEWS_FEED_ENABLED=false",
    "GF_SNAPSHOTS_EXTERNAL_ENABLED=false",
  ]

  ports {
    internal = 3000
    external = 13001
    ip       = "127.0.0.1"
  }

  networks_advanced {
    name    = docker_network.monitoring.name
    aliases = ["grafana"]
  }

  mounts {
    type   = "volume"
    source = docker_volume.grafana.name
    target = "/var/lib/grafana"
  }

  mounts {
    type      = "bind"
    source    = "${local.monitoring_dir}/grafana/provisioning"
    target    = "/etc/grafana/provisioning"
    read_only = true
  }

  mounts {
    type      = "bind"
    source    = "${local.monitoring_dir}/grafana/dashboards"
    target    = "/etc/grafana/dashboards"
    read_only = true
  }

  mounts {
    type      = "bind"
    source    = "${local.secrets_dir}/grafana-admin.password"
    target    = "/run/secrets/grafana-admin-password"
    read_only = true
  }

  healthcheck {
    test     = ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:3000/api/health"]
    interval = "10s"
    timeout  = "5s"
    retries  = 12
  }

  wait                  = true
  wait_timeout          = 180
  stop_timeout          = 30
  destroy_grace_seconds = 30

  log_driver = "json-file"
  log_opts = {
    "max-size" = "10m"
    "max-file" = "3"
  }

  dynamic "labels" {
    for_each = merge(local.labels, { "lmops.config-hash" = local.config_hash.grafana })
    content {
      label = labels.key
      value = labels.value
    }
  }

  lifecycle {
    precondition {
      condition     = fileexists("${local.secrets_dir}/grafana-admin.password")
      error_message = "Create Grafana's admin password first: ${local.secrets_dir}/grafana-admin.password (docs/ops/monitoring.md)."
    }
  }
}

# CI and delivery metrics (item 11b, docs/ops/pipeline-metrics.md). The
# metrics exporter, started by the dispatcher every 5 minutes, writes them to
# files; node_exporter's textfile collector, with every other collector off,
# serves them to Prometheus (design D53). It reads only that folder.
resource "docker_container" "ops_metrics" {
  name    = "lmops-ops-metrics"
  image   = docker_image.node_exporter.image_id
  restart = "unless-stopped"
  command = [
    "--collector.disable-defaults",
    "--collector.textfile",
    "--collector.textfile.directory=/textfile",
    "--web.disable-exporter-metrics",
    "--web.listen-address=:9100",
  ]

  # The files are lmops's, owner-only. Root in the container is lmops on the
  # host under rootless Docker, so it can read them; node_exporter's usual
  # user (nobody) maps to an unrelated host account and couldn't (as for
  # Grafana's password file, D51).
  user = "0:0"

  # No published port, and not on staging's network: only Prometheus reads it.
  networks_advanced {
    name    = docker_network.monitoring.name
    aliases = ["ops-metrics"]
  }

  mounts {
    type      = "bind"
    source    = local.metrics_dir
    target    = "/textfile"
    read_only = true
  }

  healthcheck {
    test     = ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:9100/metrics"]
    interval = "10s"
    timeout  = "5s"
    retries  = 6
  }

  wait         = true
  wait_timeout = 60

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
      condition     = fileexists("${local.metrics_dir}/ci.prom")
      error_message = "Run the metrics exporter once first, so ${local.metrics_dir}/ci.prom exists (docs/ops/pipeline-metrics.md)."
    }
  }
}
