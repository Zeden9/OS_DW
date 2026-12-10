# Landing zone for the Parquet files from the local downloader + Azure Data Factory that loads them
# into the PostgreSQL warehouse.

data "azurerm_client_config" "current" {}

# Raw Parquet files: raw/flights/year=YYYY/month=MM/day=DD/flights.parquet
resource "azurerm_storage_container" "raw" {
  name                  = "raw"
  storage_account_id    = azurerm_storage_account.st.id
  container_access_type = "private"
}

# You (the account logged in to az CLI) may upload to the storage account without account keys
resource "azurerm_role_assignment" "me_blob_writer" {
  scope                = azurerm_storage_account.st.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_data_factory" "adf" {
  name                = var.adf_name
  resource_group_name = azurerm_resource_group.rg.name
  location            = azurerm_resource_group.rg.location

  identity {
    type = "SystemAssigned"
  }
}

# ADF reads the Parquet files with its managed identity (no keys stored in ADF)
resource "azurerm_role_assignment" "adf_blob_reader" {
  scope                = azurerm_storage_account.st.id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_data_factory.adf.identity[0].principal_id
}

resource "azurerm_data_factory_linked_service_azure_blob_storage" "raw" {
  name                 = "ls_blob_raw"
  data_factory_id      = azurerm_data_factory.adf.id
  service_endpoint     = azurerm_storage_account.st.primary_blob_endpoint
  use_managed_identity = true
}

# Azure Database for PostgreSQL connector version 2.0 (needed for the Script activity).
# azurerm has no resource for this connector version, so it is created through azapi.
resource "azapi_resource" "ls_warehouse" {
  type      = "Microsoft.DataFactory/factories/linkedservices@2018-06-01"
  name      = "ls_pg_warehouse"
  parent_id = azurerm_data_factory.adf.id

  schema_validation_enabled = false

  body = {
    properties = {
      type    = "AzurePostgreSql"
      version = "2.0"
      typeProperties = {
        server   = azurerm_postgresql_flexible_server.pg.fqdn
        port     = "5432"
        database = azurerm_postgresql_flexible_server_database.dw.name
        username = var.db_admin_user
        sslMode  = 3 # Required
      }
    }
  }

  # Kept out of the plan output; still stored in the local terraform.tfstate
  sensitive_body = {
    properties = {
      typeProperties = {
        password = {
          type  = "SecureString"
          value = var.db_admin_password
        }
      }
    }
  }
}

# ---------------------------------------------------------------------------
# Datasets, pipeline and trigger: a _SUCCESS marker in raw/flights/.../day=DD/ loads that day.
# ---------------------------------------------------------------------------

# One day's Parquet file; the folder (flights/year=YYYY/month=MM/day=DD) is a parameter
resource "azurerm_data_factory_dataset_parquet" "raw_flights" {
  name                = "ds_raw_flights"
  data_factory_id     = azurerm_data_factory.adf.id
  linked_service_name = azurerm_data_factory_linked_service_azure_blob_storage.raw.name
  parameters          = { folder = "" }
  compression_codec   = "snappy" # must be set; ADF Copy does not read zstd

  azure_blob_storage_location {
    container            = azurerm_storage_container.raw.name
    path                 = "@dataset().folder"
    filename             = "flights.parquet"
    dynamic_path_enabled = true
  }
}

resource "azurerm_data_factory_custom_dataset" "stg_flights" {
  name            = "ds_stg_flights_raw"
  data_factory_id = azurerm_data_factory.adf.id
  type            = "AzurePostgreSqlTable"

  linked_service {
    name = azapi_resource.ls_warehouse.name
  }

  type_properties_json = jsonencode({
    schema = "public"
    table  = "stg_flights_raw"
  })
}

locals {
  # Accepts "raw/flights/year=.../day=DD" (from the trigger) or "flights/year=.../day=DD" (manual run)
  folder_expr = "@if(startsWith(pipeline().parameters.folder_path, 'raw/'), substring(pipeline().parameters.folder_path, 4, sub(length(pipeline().parameters.folder_path), 4)), pipeline().parameters.folder_path)"
  # flights/year=2026/month=12/day=07 -> 2026-12-07
  day_expr = "@concat(replace(split(variables('folder'), '/')[1], 'year=', ''), '-', replace(split(variables('folder'), '/')[2], 'month=', ''), '-', replace(split(variables('folder'), '/')[3], 'day=', ''))"
}

resource "azurerm_data_factory_pipeline" "load_flights" {
  name            = "pl_load_flights_day"
  data_factory_id = azurerm_data_factory.adf.id
  description     = "Parquet day file -> stg_flights_raw -> load_flights_day() into the star schema"
  concurrency     = 1 # days are loaded one after another (shared staging table and dim_route)
  parameters      = { folder_path = "" }
  variables       = { folder = "", day = "" }

  activities_json = jsonencode([
    {
      name           = "SetFolder"
      type           = "SetVariable"
      typeProperties = { variableName = "folder", value = { value = local.folder_expr, type = "Expression" } }
    },
    {
      name           = "SetDay"
      type           = "SetVariable"
      dependsOn      = [{ activity = "SetFolder", dependencyConditions = ["Succeeded"] }]
      typeProperties = { variableName = "day", value = { value = local.day_expr, type = "Expression" } }
    },
    {
      name      = "CopyToStaging"
      type      = "Copy"
      dependsOn = [{ activity = "SetDay", dependencyConditions = ["Succeeded"] }]
      policy    = { timeout = "0.01:00:00", retry = 1, retryIntervalInSeconds = 120 }
      inputs = [{
        referenceName = azurerm_data_factory_dataset_parquet.raw_flights.name
        type          = "DatasetReference"
        parameters    = { folder = { value = "@variables('folder')", type = "Expression" } }
      }]
      outputs = [{ referenceName = azurerm_data_factory_custom_dataset.stg_flights.name, type = "DatasetReference" }]
      typeProperties = {
        source = {
          type          = "ParquetSource"
          storeSettings = { type = "AzureBlobStorageReadSettings", recursive = false }
        }
        sink = {
          type        = "AzurePostgreSqlSink"
          writeMethod = "CopyCommand"
          # A re-run of the same day must not duplicate staged rows
          preCopyScript = {
            value = "@concat('DELETE FROM stg_flights_raw WHERE day = DATE ''', variables('day'), '''')"
            type  = "Expression"
          }
        }
        enableStaging = false
        # Explicit mapping: the staging column "day" is computed in PostgreSQL, not copied
        translator = {
          type = "TabularTranslator"
          mappings = [for c in ["icao24", "callsign", "first_seen", "last_seen", "dep_icao", "arr_icao"] :
          { source = { name = c }, sink = { name = c } }]
        }
      }
    },
    {
      name              = "LoadDay"
      type              = "Script"
      dependsOn         = [{ activity = "CopyToStaging", dependencyConditions = ["Succeeded"] }]
      linkedServiceName = { referenceName = azapi_resource.ls_warehouse.name, type = "LinkedServiceReference" }
      typeProperties = {
        scripts = [{
          type = "Query"
          text = {
            value = "@concat('SELECT load_flights_day(DATE ''', variables('day'), ''') AS flights_loaded')"
            type  = "Expression"
          }
        }]
      }
    }
  ])
}

resource "azurerm_data_factory_trigger_blob_event" "flights_uploaded" {
  name                  = "tr_flights_uploaded"
  data_factory_id       = azurerm_data_factory.adf.id
  storage_account_id    = azurerm_storage_account.st.id
  events                = ["Microsoft.Storage.BlobCreated"]
  blob_path_begins_with = "/${azurerm_storage_container.raw.name}/blobs/flights/"
  blob_path_ends_with   = "_SUCCESS"
  ignore_empty_blobs    = true # the marker written by upload_flights.py is never empty
  activated             = true

  pipeline {
    name       = azurerm_data_factory_pipeline.load_flights.name
    parameters = { folder_path = "@triggerBody().folderPath" }
  }
}
