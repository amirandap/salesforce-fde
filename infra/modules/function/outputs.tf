output "function_name" {
  value = aws_lambda_function.this.function_name
}

output "alias_name" {
  value = aws_lambda_alias.live.name
}

output "alias_invoke_arn" {
  value = aws_lambda_alias.live.invoke_arn
}

output "log_group" {
  value = module.logs.name
}

output "environment" {
  description = "Plain settings, for tests."
  value       = var.environment
}

output "alias_arn" {
  value = aws_lambda_alias.live.arn
}
