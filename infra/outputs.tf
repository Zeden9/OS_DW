output "db_host" {
  value = azurerm_postgresql_flexible_server.pg.fqdn
}
output "container_apps_environment" {
  value = azapi_resource.env.name
}
output "etl_jobs" {
  value = { for k, j in azurerm_container_app_job.etl : k => j.name }
}
