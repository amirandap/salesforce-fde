variable "function_name" { type = string }
variable "kms_key_arn" { type = string }
variable "retention_days" { type = number }

# Created here, not by Lambda, so retention and encryption are never left at their defaults.
resource "aws_cloudwatch_log_group" "this" {
  #checkov:skip=CKV_AWS_338:Retention is a parameter per environment, 365 days in prod
  name              = "/aws/lambda/${var.function_name}"
  retention_in_days = var.retention_days
  kms_key_id        = var.kms_key_arn
}

output "name" {
  value = aws_cloudwatch_log_group.this.name
}

output "arn" {
  value = aws_cloudwatch_log_group.this.arn
}
