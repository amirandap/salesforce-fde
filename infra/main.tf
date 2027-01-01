locals {
  metrics = "salesforce-fde/${var.environment}"

  salesforce = {
    SF_DOMAIN      = var.salesforce.domain
    SF_API_VERSION = var.salesforce.api_version
  }
  name    = "${var.name_prefix}-${var.environment}"
  is_prod = var.environment == "prod"

  # A profile id is a geography and a model: us.anthropic.claude-opus-5-5. A call through it is
  # checked against the profile and against the model in the region that answers. For a global
  # profile that region is empty.
  model_name = replace(var.model.id, "/^[a-z]+\\./", "")
  model = {
    profile_arn = "arn:aws:bedrock:${var.region}:${var.aws_account_id}:inference-profile/${var.model.id}"
    foundation_arns = [
      "arn:aws:bedrock:*::foundation-model/${local.model_name}",
      "arn:aws:bedrock:::foundation-model/${local.model_name}",
    ]
  }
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
  model_arns  = concat([local.model.profile_arn], local.model.foundation_arns)
}

# Terraform creates the secrets empty. Their values are set by hand and never touch the state.
locals {
  secrets = {
    salesforce-read  = "JSON with client_id and client_secret of the read-only Salesforce app"
    salesforce-write = "JSON with client_id and client_secret of the Salesforce app that can edit opportunities"
    slack            = "JSON with the token of the Slack app"
    slack-signing    = "JSON with the signing_secret of the Slack app"
  }
  secret_arns = { for name, secret in aws_secretsmanager_secret.this : name => secret.arn }
}

resource "aws_secretsmanager_secret" "this" {
  #checkov:skip=CKV2_AWS_57:Neither service has a rotation API for these. A new value is used right away
  for_each = local.secrets

  name                    = "${local.name}/${each.key}"
  description             = each.value
  kms_key_id              = module.encryption.key_arn
  recovery_window_in_days = local.is_prod ? 30 : 7
}

module "tables" {
  source   = "./modules/table"
  for_each = local.tables

  name                = "${local.name}-${each.key}"
  kms_key_arn         = module.encryption.key_arn
  deletion_protection = local.is_prod
  keys                = each.value.keys
  expires_attribute   = each.value.expires
  stream              = each.key == "proposals"
}

locals {
  tables = {
    settings   = { keys = { partition = "scope", sort = "version", sort_type = "N" }, expires = "" }
    proposals  = { keys = { partition = "id" }, expires = "expires_at" }
    deliveries = { keys = { partition = "id" }, expires = "expires_at" }
  }
}

module "audit" {
  source = "./modules/archive"

  name        = "${local.name}-audit-${var.aws_account_id}"
  kms_key_arn = module.encryption.key_arn
  lock        = var.audit_lock
}

module "identity" {
  source = "./modules/identity"

  name                = local.name
  region              = var.region
  account_id          = var.aws_account_id
  deletion_protection = local.is_prod
  mfa                 = var.mfa

  clients = merge(
    { for name, client in var.clients : name => merge(client, { scope = "read" }) },
    {
      settings-page = {
        callback_urls        = [local.settings_url]
        logout_urls          = [local.settings_url]
        access_token_minutes = 60
        refresh_token_days   = 1
        scope                = "settings"
      }
    },
  )
}

locals {
  settings_url      = "${module.api.endpoint}/settings"
  assistant_clients = [for name, id in module.identity.client_ids : id if name != "settings-page"]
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
  }

  functions = {
    for name in ["mcp", "decision", "questions", "settings"] : name => {
      name       = module.functions[name].function_name
      alias      = module.functions[name].alias_name
      invoke_arn = module.functions[name].alias_invoke_arn
    }
  }

  routes = {
    "ANY /mcp"          = { function = "mcp", scope = module.identity.read_scope }
    "GET /api/settings" = { function = "settings", scope = module.identity.settings_scope }
    "PUT /api/settings" = { function = "settings", scope = module.identity.settings_scope }

    # Tells a client where to sign in, so it answers before there is a token. RFC 9728.
    "GET /.well-known/oauth-protected-resource/mcp" = { function = "mcp" }
    # Slack has no token of ours. The function checks its signature.
    "POST /slack/actions" = { function = "decision" }
    "POST /slack/events"  = { function = "questions" }
    # The page itself. Its data comes from /api/settings.
    "GET /settings"        = { function = "settings" }
    "GET /settings/{file}" = { function = "settings" }
  }
}

module "jobs_queue" {
  source = "./modules/queue"

  name        = "${local.name}-jobs"
  kms_key_arn = module.encryption.key_arn
  # AWS asks for six times the function timeout, so a slow job is not started twice.
  visibility_timeout_seconds = 6 * var.jobs_function.timeout_seconds
  max_attempts               = var.jobs_function.max_attempts
}

module "schedules" {
  source = "./modules/schedules"

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  kms_key_arn          = module.encryption.key_arn
  permissions_boundary = module.boundary.arn
  queue_arn            = module.jobs_queue.arn

  # Whether each job does anything, and at what time, is decided in the settings page.
  schedules = {
    pipeline-summary = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "pipeline_summary" })
    }
    renewal-radar = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "renewal_radar" })
    }
    find-meetings = {
      enabled    = true
      expression = "cron(0/${var.look_for_meetings_every} * * * ? *)"
      message    = jsonencode({ job = "find_meetings", every_minutes = var.look_for_meetings_every })
    }
    find-cases = {
      enabled    = true
      expression = "cron(0/${var.look_for_cases_every} * * * ? *)"
      message    = jsonencode({ job = "find_cases", every_minutes = var.look_for_cases_every })
    }
  }
}

module "approval_flow" {
  source = "./modules/approval_flow"

  name                   = local.workflow_name
  region                 = var.region
  account_id             = var.aws_account_id
  kms_key_arn            = module.encryption.key_arn
  permissions_boundary   = module.boundary.arn
  log_retention_days     = var.log_retention_days
  approvals_function_arn = module.functions["approvals"].alias_arn
  writer_function_arn    = module.functions["writer"].alias_arn
  table                  = module.tables["proposals"]
}

module "monitoring" {
  source = "./modules/monitoring"

  name              = local.name
  region            = var.region
  kms_key_arn       = module.encryption.key_arn
  metrics_namespace = local.metrics
  emails            = var.alarms.emails
  api_id            = module.api.id
  state_machine_arn = module.approval_flow.arn
  failed_jobs_queue = "${local.name}-jobs-failed.fifo"
  archive_function  = module.functions["archive"].function_name
  monthly_budget    = var.alarms.monthly_budget
  model_operations  = ["call_notes", "case_triage", "crm_question", "customer_email", "deal_note", "support_email"]

  functions = {
    for name, function in local.functions : name => {
      name            = "${local.name}-${name}"
      timeout_seconds = function.settings.timeout_seconds
    }
  }

  limits = {
    errors          = var.alarms.errors
    model_cost      = var.alarms.model_cost_per_day
    rejected        = var.alarms.rejected_percent
    slow_percent    = var.alarms.slow_percent
    archive_lag_min = var.alarms.archive_lag_minutes
  }
}

module "release" {
  source = "./modules/release"

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  permissions_boundary = module.boundary.arn
  traffic              = var.release_traffic

  functions = {
    for name in keys(local.functions) : name => {
      name  = "${local.name}-${name}"
      alias = module.functions[name].alias_name
    }
  }
}

module "evals" {
  source = "./modules/evals"

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  kms_key_arn          = module.encryption.key_arn
  permissions_boundary = module.boundary.arn
  scan_limit_gb        = var.athena_scan_limit_gb
  runs_days            = var.run_history_days
  model                = local.model

  # The IDs stay the same if the repository or its owner changes name, or someone takes the old one.
  runner = var.github == null ? null : join("", [
    "repo:${var.github.owner}@${var.github.owner_id}/${var.github.repository}@${var.github.repository_id}",
    ":environment:${var.environment}-check",
  ])
}

module "runs" {
  source = "./modules/runs"

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  kms_key_arn          = module.encryption.key_arn
  permissions_boundary = module.boundary.arn
  history              = { bucket = module.evals.bucket, database = module.evals.database, workgroup = module.evals.workgroup }
  log_groups           = { for name, function in module.functions : name => function.log_group }
}

module "model_log" {
  source = "./modules/model_log"
  count  = var.model_log == null ? 0 : 1

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  kms_key_arn          = module.encryption.key_arn
  permissions_boundary = module.boundary.arn
  days                 = var.model_log.days
  auditors             = var.model_log.auditors
}
