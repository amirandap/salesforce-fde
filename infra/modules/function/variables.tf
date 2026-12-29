variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "image_uri" { type = string }
variable "kms_key_arn" { type = string }
variable "permissions_boundary" { type = string }
variable "log_retention_days" { type = number }

variable "handler" {
  description = "Python function inside the image, for example salesforce_fde.functions.mcp."
  type        = string
}

variable "settings" {
  description = "Memory, time and concurrency."
  type = object({
    memory_mb            = number
    timeout_seconds      = number
    reserved_concurrency = number
  })
}

variable "environment" {
  description = "Plain settings. Credentials go in `secret_arns`."
  type        = map(string)
  default     = {}
}

variable "secret_arns" {
  description = "Secrets this function may read. Nothing else can be read."
  type        = set(string)
  default     = []
}
