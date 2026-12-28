locals {
  name      = "${var.name_prefix}-${var.environment}"
  functions = toset(["mcp", "jobs", "writer"])
}

module "encryption" {
  source = "./modules/encryption"

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  deletion_window_days = var.kms_deletion_window_days
}

module "registry" {
  source = "./modules/registry"

  name           = local.name
  kms_key_arn    = module.encryption.key_arn
  images_to_keep = var.images_to_keep
}

module "logs" {
  source   = "./modules/logs"
  for_each = local.functions

  function_name  = "${local.name}-${each.key}"
  kms_key_arn    = module.encryption.key_arn
  retention_days = var.log_retention_days
}
