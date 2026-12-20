variable "secrets_dir" {
  description = "Folder with the database password files, readable only by the account running Terraform. Empty means ~/.config/lm-ops."
  type        = string
  default     = ""
}

variable "metrics_dir" {
  description = "Folder the metrics exporter writes ci.prom and delivery.prom to (item 11b). Empty means ~/.local/state/lm-ops/metrics."
  type        = string
  default     = ""
}

variable "postgres_image" {
  description = "PostgreSQL image for the ops store and the staging database: the major version production uses (docker-compose.production.yml), pinned by digest."
  type        = string
  default     = "postgres:16-alpine@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93"

  validation {
    condition     = can(regex("^postgres:16[-.a-z0-9]*(@sha256:[0-9a-f]{64})?$", var.postgres_image))
    error_message = "Use a PostgreSQL 16 image (postgres:16-...), optionally pinned with @sha256:<digest>. A new major version needs a dump and restore, not a new image."
  }
}

# Monitoring (item 11a). Each image pinned by its multi-platform digest.

variable "prometheus_image" {
  description = "Prometheus image, pinned by digest."
  type        = string
  default     = "prom/prometheus:v3.17.0@sha256:a6f2ddb4d32d78318cb4b13444db5bc15121785be19b74599ae1067a9a20761c"

  validation {
    condition     = can(regex("^prom/prometheus:v3\\.[0-9.]+@sha256:[0-9a-f]{64}$", var.prometheus_image))
    error_message = "Use prom/prometheus:v3.<x>.<y>@sha256:<digest>."
  }
}

variable "blackbox_image" {
  description = "Blackbox exporter image, pinned by digest."
  type        = string
  default     = "prom/blackbox-exporter:v0.30.0@sha256:a4b19cef2800d1ab47dd77f7feb9cd9295d45419b0354339f45c912358b5286e"

  validation {
    condition     = can(regex("^prom/blackbox-exporter:v0\\.[0-9.]+@sha256:[0-9a-f]{64}$", var.blackbox_image))
    error_message = "Use prom/blackbox-exporter:v0.<x>.<y>@sha256:<digest>."
  }
}

variable "node_exporter_image" {
  description = "node_exporter image, for its textfile collector only (item 11b), pinned by digest."
  type        = string
  default     = "prom/node-exporter:v1.13.1@sha256:7296504d4ada44b7d7ab4431e27e9f9900d8488f8d55842f4b12ae2704e16dfe"

  validation {
    condition     = can(regex("^prom/node-exporter:v[0-9.]+@sha256:[0-9a-f]{64}$", var.node_exporter_image))
    error_message = "Use prom/node-exporter:v<version>@sha256:<digest>."
  }
}

variable "grafana_image" {
  description = "Grafana image (grafana/grafana is the open-source edition since 12.4), pinned by digest."
  type        = string
  default     = "grafana/grafana:13.4.0@sha256:0dcf4655bb133fe9f477dadc16c89b28d3da234b4598221ea693c391ac0d68b2"

  validation {
    condition     = can(regex("^grafana/grafana:1[0-9]\\.[0-9.]+@sha256:[0-9a-f]{64}$", var.grafana_image))
    error_message = "Use grafana/grafana:<version>@sha256:<digest>."
  }
}
