variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "kms_key_arn" { type = string }
variable "permissions_boundary" { type = string }
variable "log_retention_days" { type = number }

variable "image_uri" {
  description = "Image of this project. Null when there is a package."
  type        = string
}

variable "package" {
  description = "Zip for Node.js to run in place of the image."
  type        = string
  default     = null
}

variable "handler" {
  description = "Function inside the image or the package, for example salesforce_fde.functions.mcp."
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

variable "extra_policy" {
  description = "Policy document with what only this function needs, as JSON."
  type        = string
  default     = null
}

variable "queue" {
  description = "Queue whose messages run the function, one at a time."
  type = object({
    arn             = string
    max_concurrency = number
  })
  default = null
}

variable "stream" {
  description = "Table stream whose changes run the function, in order."
  type        = object({ arn = string })
  default     = null
}

variable "secret_arns" {
  description = "Secrets this function may read. Nothing else can be read."
  type        = set(string)
  default     = []
}
