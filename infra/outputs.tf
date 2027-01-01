output "mcp_url" {
  description = "Address to give an MCP client."
  value       = "${module.api.endpoint}/mcp"
}

output "client_ids" {
  description = "OAuth client id of each assistant."
  value       = { for name, id in module.identity.client_ids : name => id if name != "settings-page" }
}

output "sign_in_url" {
  value = module.identity.sign_in_url
}

output "repository_url" {
  description = "Where the release pushes images."
  value       = module.registry.repository_url
}

output "kms_key_arn" {
  value = module.encryption.key_arn
}

output "secrets" {
  description = "Secrets to fill, with the JSON each one expects."
  value       = { for name, secret in aws_secretsmanager_secret.this : secret.name => secret.description }
}

output "settings_url" {
  description = "Where people in the admins group choose channels, approvers and schedules."
  value       = local.settings_url
}

output "slack_actions_url" {
  description = "Interactivity request URL of the Slack app."
  value       = "${module.api.endpoint}/slack/actions"
}

output "slack_events_url" {
  description = "Event request URL of the Slack app."
  value       = "${module.api.endpoint}/slack/events"
}

output "user_pool_id" {
  value = module.identity.user_pool.id
}

output "release_application" {
  description = "CodeDeploy application that scripts/release.py moves traffic with."
  value       = module.release.application
}

output "evals" {
  description = "Bucket of the eval results and the Athena workgroup to query them."
  value       = { bucket = module.evals.bucket, workgroup = module.evals.workgroup }
}

output "model_log" {
  description = "Bucket with what the model reads and writes, and the role that can open it."
  value       = one([for log in module.model_log : { bucket = log.bucket, auditor_role = log.auditor_role }])
}

output "model" {
  description = "Model that reads call notes, for the release to test before anything changes."
  value       = var.model
}

output "phone_flow_id" {
  description = "Flow of Amazon Connect to choose for the phone number."
  value       = one(module.phone[*].flow_id)
}

output "mail_intake" {
  description = "Where the emails are kept, and the address for the push subscription of Pub/Sub."
  value = !local.mail ? null : {
    bucket     = module.mail_intake[0].bucket
    notice_url = local.mail_from_gmail ? "${module.api.endpoint}/mail/notice" : null
  }
}
