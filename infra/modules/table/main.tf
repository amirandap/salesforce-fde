variable "name" { type = string }
variable "kms_key_arn" { type = string }
variable "deletion_protection" { type = bool }

variable "keys" {
  description = "Partition key and, if there is one, sort key. The type is S or N."
  type = object({
    partition = string
    sort      = optional(string)
    sort_type = optional(string, "S")
  })
}

variable "expires_attribute" {
  description = "Attribute with the moment an item can go. Empty keeps everything."
  type        = string
  default     = ""
}

variable "stream" {
  description = "Publish every change for another function to read."
  type        = bool
  default     = false
}

resource "aws_dynamodb_table" "this" {
  name                        = var.name
  billing_mode                = "PAY_PER_REQUEST"
  hash_key                    = var.keys.partition
  range_key                   = var.keys.sort
  deletion_protection_enabled = var.deletion_protection
  stream_enabled              = var.stream
  stream_view_type            = var.stream ? "NEW_AND_OLD_IMAGES" : null

  attribute {
    name = var.keys.partition
    type = "S"
  }

  dynamic "attribute" {
    for_each = var.keys.sort == null ? [] : [1]
    content {
      name = var.keys.sort
      type = var.keys.sort_type
    }
  }

  dynamic "ttl" {
    for_each = var.expires_attribute == "" ? [] : [1]
    content {
      attribute_name = var.expires_attribute
      enabled        = true
    }
  }

  point_in_time_recovery {
    enabled = true
  }

  server_side_encryption {
    enabled     = true
    kms_key_arn = var.kms_key_arn
  }
}

output "name" {
  value = aws_dynamodb_table.this.name
}

output "arn" {
  value = aws_dynamodb_table.this.arn
}

output "stream_arn" {
  value = aws_dynamodb_table.this.stream_arn
}
