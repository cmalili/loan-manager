variable "secrets_dir" {
  description = "Folder with the database password files, readable only by the account running Terraform. Empty means ~/.config/lm-ops."
  type        = string
  default     = ""
}

variable "postgres_image" {
  description = "PostgreSQL image for the ops store and the staging database: the major version production uses (docker-compose.production.yml), pinned by digest."
  type        = string
  default     = "postgres:16-alpine"

  validation {
    condition     = can(regex("^postgres:16[-.a-z0-9]*(@sha256:[0-9a-f]{64})?$", var.postgres_image))
    error_message = "Use a PostgreSQL 16 image (postgres:16-...), optionally pinned with @sha256:<digest>. A new major version needs a dump and restore, not a new image."
  }
}
