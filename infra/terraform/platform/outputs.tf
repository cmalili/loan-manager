# Names and addresses only: no passwords, here or anywhere in the state.

output "ops_store" {
  description = "Where the ops servers, agents and CLIs find the ops store."
  value = {
    container = docker_container.ops_store.name
    address   = "127.0.0.1:15432"
    database  = "lmops_ops"
    volume    = docker_volume.ops_store.name
  }
}

output "staging_db" {
  description = "Where staging's backend finds its database (item 10)."
  value = {
    container = docker_container.staging_db.name
    network   = docker_network.staging.name
    address   = "postgres:5432"
    database  = "loan_manager"
    volume    = docker_volume.staging_db.name
  }
}

output "postgres_image" {
  description = "The PostgreSQL image both databases run."
  value       = docker_image.postgres.name
}

output "monitoring" {
  description = "Where Prometheus and Grafana answer, from the host (item 11a), and where the CI and delivery metrics come from (item 11b)."
  value = {
    prometheus  = "http://127.0.0.1:19090"
    grafana     = "http://127.0.0.1:13001"
    network     = docker_network.monitoring.name
    ops_metrics = "${local.metrics_dir} (served on ops-metrics:9100, monitoring network only)"
  }
}
