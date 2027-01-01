variable "aws_account_id" {
  description = "Target account. Terraform refuses to run against any other."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.aws_account_id))
    error_message = "aws_account_id must be 12 digits."
  }
}

variable "region" {
  description = "Region for every resource."
  type        = string
  default     = "us-east-1"

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.region))
    error_message = "region must look like us-east-1."
  }
}

variable "environment" {
  description = "Deployment environment."
  type        = string

  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be dev, staging or prod."
  }
}

variable "name_prefix" {
  description = "First part of every resource name."
  type        = string
  default     = "salesforce-fde"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,20}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 4 to 22 lowercase letters, digits or hyphens."
  }
}

variable "tags" {
  description = "Extra tags for every resource."
  type        = map(string)
  default     = {}
}

variable "log_retention_days" {
  description = "How long CloudWatch keeps function logs."
  type        = number
  default     = 30

  validation {
    condition     = contains([7, 14, 30, 60, 90, 180, 365], var.log_retention_days)
    error_message = "log_retention_days must be 7, 14, 30, 60, 90, 180 or 365."
  }

  validation {
    condition     = var.environment != "prod" || var.log_retention_days >= 90
    error_message = "prod keeps logs for at least 90 days."
  }
}

variable "kms_deletion_window_days" {
  description = "Waiting period before a deleted key is gone for good."
  type        = number
  default     = 30

  validation {
    condition     = var.kms_deletion_window_days >= 7 && var.kms_deletion_window_days <= 30
    error_message = "kms_deletion_window_days must be between 7 and 30."
  }
}

variable "images_to_keep" {
  description = "Released container images kept for rollback."
  type        = number
  default     = 10

  validation {
    condition     = var.images_to_keep >= 2
    error_message = "Keep at least 2 images, or there is nothing to roll back to."
  }
}

variable "image_tag" {
  description = "Tag of the image to run. The release passes the commit."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$", var.image_tag)) && var.image_tag != "latest"
    error_message = "image_tag must be a fixed tag, not latest."
  }
}

variable "salesforce" {
  description = "Salesforce org to read. Its credentials go in Secrets Manager, never here."
  type = object({
    domain      = string
    api_version = optional(string, "66.0")
  })

  validation {
    condition     = can(regex("^https://[a-z0-9.-]+\\.my\\.salesforce\\.com$", var.salesforce.domain))
    error_message = "salesforce.domain must look like https://yourcompany.my.salesforce.com."
  }

  validation {
    condition     = can(regex("^[0-9]{2,3}\\.0$", var.salesforce.api_version))
    error_message = "salesforce.api_version must look like 66.0."
  }
}

variable "mcp_function" {
  description = "Size of the function that serves the tools. -1 leaves its concurrency unreserved."
  type = object({
    memory_mb            = optional(number, 1024)
    timeout_seconds      = optional(number, 28)
    reserved_concurrency = optional(number, -1)
  })
  default = {}

  validation {
    condition     = var.mcp_function.memory_mb >= 512 && var.mcp_function.memory_mb <= 10240
    error_message = "mcp_function.memory_mb must be between 512 and 10240."
  }

  validation {
    condition     = var.mcp_function.timeout_seconds >= 5 && var.mcp_function.timeout_seconds <= 29
    error_message = "API Gateway gives up at 30 seconds, so the function needs 29 or less."
  }

  validation {
    condition     = var.mcp_function.reserved_concurrency == -1 || var.mcp_function.reserved_concurrency >= 1
    error_message = "mcp_function.reserved_concurrency must be -1 or at least 1. Zero turns it off."
  }
}

variable "api_throttle" {
  description = "Requests the API accepts across all clients."
  type = object({
    burst           = optional(number, 20)
    rate_per_second = optional(number, 10)
  })
  default = {}

  validation {
    condition     = var.api_throttle.burst >= 1 && var.api_throttle.rate_per_second >= 1
    error_message = "api_throttle values must be 1 or more, or nothing gets through."
  }
}

variable "mfa" {
  description = "Second factor at sign in: OFF, OPTIONAL or ON."
  type        = string
  default     = "ON"

  validation {
    condition     = contains(["OFF", "OPTIONAL", "ON"], var.mfa)
    error_message = "mfa must be OFF, OPTIONAL or ON."
  }

  validation {
    condition     = var.environment != "prod" || var.mfa == "ON"
    error_message = "prod requires a second factor."
  }
}

variable "clients" {
  description = "Assistants allowed to sign people in, by name."
  type = map(object({
    callback_urls        = set(string)
    access_token_minutes = optional(number, 60)
    refresh_token_days   = optional(number, 7)
  }))

  validation {
    condition     = length(var.clients) > 0
    error_message = "Without a client nobody can sign in."
  }

  validation {
    condition = alltrue(flatten([
      for client in var.clients : [
        for url in client.callback_urls : can(regex("^(https://|http://localhost[:/])", url))
      ]
    ]))
    error_message = "Callback URLs must use https, or http on localhost."
  }

  validation {
    condition = alltrue([
      for client in var.clients : client.access_token_minutes >= 5 && client.access_token_minutes <= 1440
    ])
    error_message = "access_token_minutes must be between 5 and 1440."
  }
}

variable "jobs_function" {
  description = "Size of the function that runs scheduled work, and how hard it tries."
  type = object({
    memory_mb            = optional(number, 512)
    timeout_seconds      = optional(number, 150) # a question can ask the model five times
    reserved_concurrency = optional(number, -1)
    max_concurrency      = optional(number, 2)
    max_attempts         = optional(number, 3)
  })
  default = {}

  validation {
    condition     = var.jobs_function.memory_mb >= 512 && var.jobs_function.memory_mb <= 10240
    error_message = "jobs_function.memory_mb must be between 512 and 10240."
  }

  validation {
    condition     = var.jobs_function.timeout_seconds >= 30 && var.jobs_function.timeout_seconds <= 900
    error_message = "jobs_function.timeout_seconds must be between 30 and 900."
  }

  validation {
    condition     = var.jobs_function.max_concurrency >= 2 && var.jobs_function.max_concurrency <= 1000
    error_message = "SQS starts at 2 functions at once, so max_concurrency must be between 2 and 1000."
  }

  validation {
    condition     = var.jobs_function.reserved_concurrency == -1 || var.jobs_function.reserved_concurrency >= var.jobs_function.max_concurrency
    error_message = "Reserve at least max_concurrency, or jobs fail for lack of room."
  }

  validation {
    condition     = var.jobs_function.max_attempts >= 1 && var.jobs_function.max_attempts <= 10
    error_message = "jobs_function.max_attempts must be between 1 and 10."
  }
}

variable "stripe" {
  description = "Whether signed deals are compared with what Stripe bills. Adds a secret for its restricted key."
  type        = bool
  default     = false
}

variable "phone" {
  description = <<-TEXT
    Answer the phone with Amazon Connect. Null leaves it out. The instance and the queue already
    exist, by their ids. speech_model_arn is a speech to speech model of Bedrock, like Nova Sonic.
  TEXT
  type = object({
    instance_id      = string
    queue_id         = string
    voice            = optional(object({ name = string, engine = string }), { name = "Matthew", engine = "neural" })
    speech_model_arn = optional(string)
    memory_mb        = optional(number, 1024) # also decides the CPU, and somebody is waiting
  })
  default = null

  validation {
    condition     = var.phone == null ? true : alltrue([for id in [var.phone.instance_id, var.phone.queue_id] : can(regex("^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", id))])
    error_message = "phone.instance_id and phone.queue_id are the ids at the end of their ARNs."
  }

  validation {
    condition     = var.phone == null ? true : contains(["standard", "neural", "long-form", "generative"], var.phone.voice.engine)
    error_message = "phone.voice.engine must be standard, neural, long-form or generative."
  }

  validation {
    condition     = try(var.phone.speech_model_arn, null) == null ? true : startswith(var.phone.speech_model_arn, "arn:aws:bedrock:") && var.phone.voice.engine == "generative"
    error_message = "phone.speech_model_arn is the ARN of a Bedrock model, and it speaks with a generative voice."
  }

  validation {
    condition     = var.phone == null ? true : var.phone.memory_mb >= 512 && var.phone.memory_mb <= 10240
    error_message = "phone.memory_mb must be between 512 and 10240."
  }
}

variable "look_for_cases_every" {
  description = "Minutes between two searches for new support cases."
  type        = number
  default     = 5

  validation {
    condition     = contains([5, 10, 15, 30], var.look_for_cases_every)
    error_message = "look_for_cases_every must be 5, 10, 15 or 30."
  }
}

variable "look_for_meetings_every" {
  description = "Minutes between two searches for upcoming meetings."
  type        = number
  default     = 15

  validation {
    condition     = contains([5, 10, 15, 30], var.look_for_meetings_every)
    error_message = "look_for_meetings_every must be 5, 10, 15 or 30."
  }
}

variable "change_functions" {
  description = "Size of the functions behind approvals, settings and the audit archive."
  type = object({
    memory_mb            = optional(number, 512)
    timeout_seconds      = optional(number, 28)
    reserved_concurrency = optional(number, -1)
  })
  default = {}

  validation {
    condition     = var.change_functions.memory_mb >= 256 && var.change_functions.memory_mb <= 10240
    error_message = "change_functions.memory_mb must be between 256 and 10240."
  }

  validation {
    condition     = var.change_functions.timeout_seconds >= 10 && var.change_functions.timeout_seconds <= 29
    error_message = "Two of them answer the API, which gives up at 30 seconds. Use 10 to 29."
  }
}

variable "audit_lock" {
  description = "How long an audit entry cannot be changed or deleted."
  type = object({
    mode = optional(string, "GOVERNANCE")
    days = optional(number, 1)
  })
  default = {}

  validation {
    condition     = contains(["GOVERNANCE", "COMPLIANCE"], var.audit_lock.mode)
    error_message = "audit_lock.mode must be GOVERNANCE or COMPLIANCE."
  }

  validation {
    condition     = var.audit_lock.days >= 1 && (var.environment != "prod" || var.audit_lock.days >= 365)
    error_message = "prod keeps audit entries locked for at least 365 days."
  }
}

variable "alarms" {
  description = "Who hears about problems and how much is too much."
  type = object({
    emails              = optional(set(string), [])
    errors              = optional(number, 1)
    slow_percent        = optional(number, 80)
    archive_lag_minutes = optional(number, 60)
    model_cost_per_day  = optional(number, 5)
    rejected_percent    = optional(number, 50)
    monthly_budget      = optional(number)
  })
  default = {}

  validation {
    condition = var.alarms.monthly_budget == null ? true : (
      var.alarms.monthly_budget > 0 && length(var.alarms.emails) > 0 && length(var.alarms.emails) <= 10
    )
    error_message = "alarms.monthly_budget is dollars, and needs from 1 to 10 alarms.emails to write to."
  }

  validation {
    condition     = var.alarms.model_cost_per_day > 0
    error_message = "alarms.model_cost_per_day must be more than 0 dollars."
  }

  validation {
    condition     = var.alarms.rejected_percent >= 1 && var.alarms.rejected_percent <= 100
    error_message = "alarms.rejected_percent must be between 1 and 100."
  }

  validation {
    condition     = var.alarms.slow_percent >= 10 && var.alarms.slow_percent <= 95
    error_message = "alarms.slow_percent must be between 10 and 95."
  }

  validation {
    condition     = var.alarms.archive_lag_minutes >= 5 && var.alarms.archive_lag_minutes <= 720
    error_message = "alarms.archive_lag_minutes must be between 5 and 720. The stream only keeps a day."
  }
}

variable "model" {
  description = "Bedrock model that reads call notes. Prices are dollars per million tokens, for the cost metric."
  type = object({
    id           = optional(string, "us.anthropic.claude-opus-5-5")
    input_price  = optional(number, 4.4)
    output_price = optional(number, 22)
    effort       = optional(string, "low")
  })
  default = {}

  validation {
    condition     = can(regex("^(global|us|eu|apac|jp|au)\\.[a-z0-9]+\\.[a-z0-9.:-]+$", var.model.id))
    error_message = "model.id must be an inference profile, like us.anthropic.claude-opus-5-5."
  }

  validation {
    condition     = var.model.input_price > 0 && var.model.output_price > 0
    error_message = "Without prices the cost alarm would never ring."
  }

  validation {
    condition     = contains(["low", "medium", "high"], var.model.effort)
    error_message = "model.effort must be low, medium or high. More does not fit in the time an assistant waits."
  }
}

variable "mail_intake" {
  description = <<-TEXT
    Receive the emails of customers, from Amazon SES, from Gmail or from both. Null leaves it off.
    `package` is the zip of the intake, which is not part of this repository. Which mailboxes are
    read, who can write and what each mailbox is for is in the settings page.
  TEXT
  type = object({
    package         = string
    keep_days       = optional(number, 15)
    memory_mb       = optional(number, 512)
    timeout_seconds = optional(number, 120)
    max_attempts    = optional(number, 5)
    ses = optional(object({
      rule_set = string
      domains  = set(string)
    }))
    gmail = optional(object({
      topic        = string
      push_account = string
    }))
  })
  default = null

  validation {
    condition     = var.mail_intake == null ? true : fileexists(var.mail_intake.package)
    error_message = "mail_intake.package is not there. Paths start in infra/."
  }

  validation {
    condition     = var.mail_intake == null ? true : var.mail_intake.ses != null || var.mail_intake.gmail != null
    error_message = "mail_intake needs ses, gmail or both."
  }

  validation {
    condition     = var.mail_intake == null ? true : var.mail_intake.keep_days >= 15 && var.mail_intake.keep_days <= 90
    error_message = "mail_intake.keep_days must be between 15 and 90. What fails can wait 14 days for someone."
  }

  validation {
    condition     = var.mail_intake == null ? true : var.mail_intake.timeout_seconds >= 30 && var.mail_intake.timeout_seconds <= 900
    error_message = "mail_intake.timeout_seconds must be between 30 and 900."
  }

  validation {
    condition = try(var.mail_intake.ses, null) == null ? true : length(var.mail_intake.ses.domains) > 0 && alltrue([
      for domain in var.mail_intake.ses.domains : can(regex("^[a-z0-9-]+(\\.[a-z0-9-]+)+$", domain))
    ])
    error_message = "mail_intake.ses.domains needs at least one domain. Without any, SES would leave here the email of the whole account."
  }

  validation {
    condition = try(var.mail_intake.gmail, null) == null ? true : (
      can(regex("^projects/[^/]+/topics/[^/]+$", var.mail_intake.gmail.topic)) &&
      endswith(var.mail_intake.gmail.push_account, ".iam.gserviceaccount.com")
    )
    error_message = "mail_intake.gmail.topic looks like projects/NAME/topics/NAME, and push_account is the service account that signs its notices."
  }
}

variable "run_history_days" {
  description = "Days that the history of runs is kept."
  type        = number
  default     = 400

  validation {
    condition     = var.run_history_days >= 30
    error_message = "run_history_days must be 30 or more."
  }
}

variable "model_log" {
  description = <<-TEXT
    Keep what the model reads and writes, word by word, to study a wrong answer. Null leaves it off.
    It records every Bedrock call of the account in the region, whoever makes it.
  TEXT
  type = object({
    days     = optional(number, 7)
    auditors = set(string)
  })
  default = null

  validation {
    condition     = var.model_log == null || var.environment != "prod"
    error_message = "model_log would keep the text of real customers. It cannot be used in prod."
  }

  validation {
    condition     = var.model_log == null ? true : var.model_log.days >= 1 && var.model_log.days <= 30
    error_message = "model_log.days must be between 1 and 30."
  }

  validation {
    condition = var.model_log == null ? true : length(var.model_log.auditors) > 0 && alltrue([
      for arn in var.model_log.auditors : can(regex("^arn:aws:iam::[0-9]{12}:(user|role)/", arn))
    ])
    error_message = "model_log.auditors needs at least one user or role, by its ARN."
  }
}

variable "release_traffic" {
  description = "How a new version takes over from the old one, as a CodeDeploy configuration."
  type        = string
  default     = "CodeDeployDefault.LambdaCanary10Percent5Minutes"

  validation {
    condition = contains([
      "CodeDeployDefault.LambdaAllAtOnce",
      "CodeDeployDefault.LambdaCanary10Percent5Minutes",
      "CodeDeployDefault.LambdaCanary10Percent10Minutes",
      "CodeDeployDefault.LambdaCanary10Percent15Minutes",
      "CodeDeployDefault.LambdaCanary10Percent30Minutes",
      "CodeDeployDefault.LambdaLinear10PercentEvery1Minute",
      "CodeDeployDefault.LambdaLinear10PercentEvery2Minutes",
      "CodeDeployDefault.LambdaLinear10PercentEvery3Minutes",
      "CodeDeployDefault.LambdaLinear10PercentEvery10Minutes",
    ], var.release_traffic)
    error_message = "release_traffic must be a CodeDeploy configuration for Lambda."
  }

  validation {
    condition     = var.environment != "prod" || var.release_traffic != "CodeDeployDefault.LambdaAllAtOnce"
    error_message = "prod moves traffic in steps, so a bad version can go back."
  }
}

variable "athena_scan_limit_gb" {
  description = "Athena stops a query over the eval history that would read more than this."
  type        = number
  default     = 1

  validation {
    condition     = var.athena_scan_limit_gb >= 1 && floor(var.athena_scan_limit_gb) == var.athena_scan_limit_gb
    error_message = "athena_scan_limit_gb must be a whole number, 1 or more."
  }
}

variable "github" {
  description = "Repository whose release runs the evals. Leave it out to run them only by hand."
  type = object({
    owner         = string
    owner_id      = string
    repository    = string
    repository_id = string
  })
  default = null
}
