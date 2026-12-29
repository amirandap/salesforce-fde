locals {
  name    = "${var.name_prefix}-${var.environment}"
  is_prod = var.environment == "prod"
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
  region         = var.region
  account_id     = var.aws_account_id
  kms_key_arn    = module.encryption.key_arn
  images_to_keep = var.images_to_keep
}

module "boundary" {
  source = "./modules/boundary"

  name        = local.name
  region      = var.region
  account_id  = var.aws_account_id
  kms_key_arn = module.encryption.key_arn
}

# Terraform creates the secret empty. Its value is set by hand and never touches the state.
resource "aws_secretsmanager_secret" "salesforce_read" {
  #checkov:skip=CKV2_AWS_57:Salesforce has no rotation API for these. A new value is used at the next login

  name                    = "${local.name}/salesforce-read"
  description             = "JSON with client_id and client_secret of the read-only Salesforce app"
  kms_key_id              = module.encryption.key_arn
  recovery_window_in_days = local.is_prod ? 30 : 7
}

module "identity" {
  source = "./modules/identity"

  name                = local.name
  region              = var.region
  account_id          = var.aws_account_id
  deletion_protection = local.is_prod
  mfa                 = var.mfa
  clients             = var.clients
}

module "mcp" {
  source = "./modules/function"

  name                 = "${local.name}-mcp"
  region               = var.region
  account_id           = var.aws_account_id
  image_uri            = "${module.registry.repository_url}:${var.image_tag}"
  handler              = "salesforce_fde.functions.mcp"
  settings             = var.mcp_function
  kms_key_arn          = module.encryption.key_arn
  permissions_boundary = module.boundary.arn
  log_retention_days   = var.log_retention_days
  secret_arns          = [aws_secretsmanager_secret.salesforce_read.arn]

  environment = {
    SF_DOMAIN           = var.salesforce.domain
    SF_API_VERSION      = var.salesforce.api_version
    SF_SECRET_ARN       = aws_secretsmanager_secret.salesforce_read.arn
    WATCH_IDLE_DAYS     = var.pipeline_rules.idle_days
    WATCH_CLOSING_DAYS  = var.pipeline_rules.closing_days
    MCP_RESOURCE_URL    = "${module.api.endpoint}/mcp"
    MCP_ISSUER          = module.identity.issuer
    MCP_SCOPE           = module.identity.read_scope
    MCP_ALLOWED_CLIENTS = join(",", values(module.identity.client_ids))
  }
}

module "api" {
  source = "./modules/api"

  name               = local.name
  kms_key_arn        = module.encryption.key_arn
  log_retention_days = var.log_retention_days
  throttle           = var.api_throttle

  auth = {
    issuer     = module.identity.issuer
    client_ids = values(module.identity.client_ids)
    scope      = module.identity.read_scope
  }

  function = {
    name       = module.mcp.function_name
    alias      = module.mcp.alias_name
    invoke_arn = module.mcp.alias_invoke_arn
  }
}
