resource "azurerm_log_analytics_workspace" "logs" {
  name                = "log-osdw"
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location
  sku                 = "PerGB2018"
  retention_in_days   = 30
}

# Container Apps environment created with azapi, not azurerm:
# Azure now creates new environments as "Express" (no jobs) unless the create request
# sets environmentMode, and the azurerm provider uses an older API that cannot set it.
resource "azapi_resource" "env" {
  type      = "Microsoft.App/managedEnvironments@2026-07-01"
  name      = "cae-osdw-std"
  parent_id = azurerm_resource_group.rg.id
  location  = azurerm_resource_group.rg.location

  schema_validation_enabled = false

  body = {
    properties = {
      environmentMode = "WorkloadProfiles"
      workloadProfiles = [
        {
          name                = "Consumption"
          workloadProfileType = "Consumption"
        }
      ]
      appLogsConfiguration = {
        destination = "log-analytics"
        logAnalyticsConfiguration = {
          customerId = azurerm_log_analytics_workspace.logs.workspace_id
          sharedKey  = azurerm_log_analytics_workspace.logs.primary_shared_key
        }
      }
    }
  }
}

locals {
  # Shared settings for all ETL jobs
  etl_env = {
    DW_HOST          = azurerm_postgresql_flexible_server.pg.fqdn
    DW_USER          = var.db_admin_user
    OPENSKY_USERNAME = var.opensky_username
    SAMPLE_S         = "300"
  }
  etl_jobs = {
    flights = {
      script  = "src/etl_flights.py"
      cpu     = 0.5
      memory  = "1Gi"
      timeout = 7200 # 2 h: up to 30 days per run
    }
    positions = {
      script  = "src/etl_positions.py"
      cpu     = 1
      memory  = "2Gi"
      timeout = 14400 # 4 h: one full day of state vectors
    }
  }
}

resource "azurerm_container_app_job" "etl" {
  for_each = local.etl_jobs

  name                         = "job-etl-${each.key}"
  resource_group_name          = azurerm_resource_group.rg.name
  location                     = azurerm_resource_group.rg.location
  container_app_environment_id = azapi_resource.env.id

  replica_timeout_in_seconds = each.value.timeout
  replica_retry_limit        = 0 # do not hammer Trino on failure
  workload_profile_name      = "Consumption"

  manual_trigger_config {
    parallelism              = 1
    replica_completion_count = 1
  }

  secret {
    name  = "dw-password"
    value = var.db_admin_password
  }
  secret {
    name  = "opensky-password"
    value = var.opensky_password
  }

  template {
    container {
      name   = "etl"
      image  = var.image
      cpu    = each.value.cpu
      memory = each.value.memory
      # Default run only prints help; real runs pass the dates when starting the job
      args = ["python", each.value.script, "--help"]

      dynamic "env" {
        for_each = local.etl_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name        = "DW_PASSWORD"
        secret_name = "dw-password"
      }
      env {
        name        = "OPENSKY_PASSWORD"
        secret_name = "opensky-password"
      }
    }
  }
}
