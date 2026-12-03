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