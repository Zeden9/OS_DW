variable "subscription_id" { type = string }
variable "location" {
  type    = string
  default = "polandcentral"
}
variable "storage_name" { type = string }

variable "db_server_name" { type = string }
variable "db_admin_user" {
  type    = string
  default = "dwadmin"
}
variable "db_admin_password" {
  type      = string
  sensitive = true
}
variable "my_ip" { type = string }

variable "image" {
  type    = string
  default = "ghcr.io/zeden9/osdw:latest"
}
variable "opensky_username" { type = string }
variable "opensky_password" {
  type      = string
  sensitive = true
}
variable "adf_name" {
  type    = string
  default = "adf-osdw-4821" # globally unique
}
