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
  receives_mail        = local.mail_from_ses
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
  reads_mail  = local.mail
  speaks      = local.phone
  speech_arn  = try(var.phone.speech_model_arn, null)
}

# Terraform creates the secrets empty. Their values are set by hand and never touch the state.
locals {
  secrets = merge(var.stripe ? { stripe = "JSON with the key of a restricted Stripe key that can only read subscriptions" } : {}, local.mail_from_gmail ? { gmail = "JSON with the client_id and client_secret of the Google app, and mailboxes with the refresh token of each address" } : {}, {
    salesforce-read  = "JSON with client_id and client_secret of the read-only Salesforce app"
    salesforce-write = "JSON with client_id and client_secret of the Salesforce app that can edit opportunities, cases, leads and accounts, and add tasks, meetings, cases, notes and comments"
    slack            = "JSON with the token of the Slack app"
    slack-signing    = "JSON with the signing_secret of the Slack app"
  })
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
  tables = { for name, table in {
    settings   = { keys = { partition = "scope", sort = "version", sort_type = "N" }, expires = "" }
    proposals  = { keys = { partition = "id" }, expires = "expires_at" }
    deliveries = { keys = { partition = "id" }, expires = "expires_at" }
    prospects  = { keys = { partition = "id" }, expires = "expires_at" } # what was found about each company, and its score
    mail       = { keys = { partition = "id" }, expires = "expires_at" } # which emails were read, and how far in Gmail
    calls      = { keys = { partition = "id" }, expires = "expires_at" } # what was said in each phone call, for 30 days
  } : name => table if !(name == "mail" && !local.mail) && !(name == "calls" && !local.phone) }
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
    for name in concat(["mcp", "decision", "questions", "settings"], local.mail_from_gmail ? ["mail-notice"] : []) : name => {
      name       = module.functions[name].function_name
      alias      = module.functions[name].alias_name
      invoke_arn = module.functions[name].alias_invoke_arn
    }
  }

  # Google has no token of ours either. The function checks who signed the notice.
  routes = merge(local.mail_from_gmail ? { "POST /mail/notice" = { function = "mail-notice" } } : {}, {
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
  })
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
  schedules = merge(local.mail_schedules, var.stripe ? {
    billing-check = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "billing_check" })
    }
    } : {}, {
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
    find-prospects = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "find_prospects" })
    }
    support-results = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "support_results" })
    }
    order-watch = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "order_watch" })
    }
    commissions = {
      enabled    = true
      expression = "cron(0 * * * ? *)"
      message    = jsonencode({ job = "commissions" })
    }
    # After the ones of the hour
    health = {
      enabled    = true
      expression = "cron(30 * * * ? *)"
      message    = jsonencode({ job = "health" })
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
  })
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
  mail = !local.mail ? null : {
    queue        = module.mail_queue[0].name
    failed_queue = module.mail_queue[0].failed_name
    rule         = module.mail_intake[0].rule
  }
  model_operations = ["call_notes", "case_triage", "crm_question", "customer_email", "deal_note", "phone_turn", "prospect_facts", "support_email"]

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

# The phone. All of it is off unless `phone` says otherwise.
locals {
  phone = var.phone != null
}

module "phone" {
  source = "./modules/phone"
  count  = local.phone ? 1 : 0

  name                 = local.name
  region               = var.region
  account_id           = var.aws_account_id
  permissions_boundary = module.boundary.arn
  instance_id          = var.phone.instance_id
  queue_id             = var.phone.queue_id
  voice                = var.phone.voice
  speech_model_arn     = var.phone.speech_model_arn
  function = {
    name  = module.functions["phone"].function_name
    alias = module.functions["phone"].alias_name
    arn   = module.functions["phone"].alias_arn
  }
}

# The intake of email. All of it is off unless `mail_intake` says otherwise.
locals {
  mail            = var.mail_intake != null
  mail_from_ses   = try(var.mail_intake.ses, null) != null
  mail_from_gmail = try(var.mail_intake.gmail, null) != null

  # Gmail forgets to tell after a week, and a notice can get lost.
  mail_schedules = { for name, schedule in {
    gmail-watch = { expression = "cron(23 5 * * ? *)", message = jsonencode({ gmail = "watch" }) }
    gmail-pull  = { expression = "rate(5 minutes)", message = jsonencode({ gmail = "pull" }) }
  } : name => merge(schedule, { enabled = true, queue_arn = module.mail_queue[0].arn }) if local.mail_from_gmail }
}

module "mail_intake" {
  source = "./modules/mail_intake"
  count  = local.mail ? 1 : 0

  name        = local.name
  region      = var.region
  account_id  = var.aws_account_id
  kms_key_arn = module.encryption.key_arn
  keep_days   = var.mail_intake.keep_days
  ses         = var.mail_intake.ses
  queue       = { arn = module.mail_queue[0].arn, failed_arn = module.mail_queue[0].failed_arn }
}

module "mail_queue" {
  source = "./modules/queue"
  count  = local.mail ? 1 : 0

  name                       = "${local.name}-mail"
  kms_key_arn                = module.encryption.key_arn
  fifo                       = false
  topic_arn                  = local.mail_from_ses ? "arn:aws:sns:${var.region}:${var.aws_account_id}:${local.name}-mail" : null
  keep_seconds               = 1209600
  visibility_timeout_seconds = 6 * var.mail_intake.timeout_seconds
  max_attempts               = var.mail_intake.max_attempts
}
