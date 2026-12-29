output "mcp_url" {
  description = "Address to give an MCP client."
  value       = "${module.api.endpoint}/mcp"
}

output "client_ids" {
  description = "OAuth client id of each assistant."
  value       = module.identity.client_ids
}

output "sign_in_url" {
  value = module.identity.sign_in_url
}

output "salesforce_secret" {
  description = "Secret to fill with client_id and client_secret."
  value       = aws_secretsmanager_secret.salesforce_read.name
}

output "repository_url" {
  description = "Where the release pushes images."
  value       = module.registry.repository_url
}

output "kms_key_arn" {
  value = module.encryption.key_arn
}

output "slack_secret" {
  description = "Secret to fill with the token of the Slack app."
  value       = aws_secretsmanager_secret.slack.name
}
