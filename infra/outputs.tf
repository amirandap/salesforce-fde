output "repository_url" {
  description = "Where the release workflow pushes images."
  value       = module.registry.repository_url
}

output "kms_key_arn" {
  value = module.encryption.key_arn
}

output "log_groups" {
  description = "Log group of each function."
  value       = { for name, group in module.logs : name => group.name }
}
