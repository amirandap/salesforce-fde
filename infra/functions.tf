# Every function: what it runs, what it is told and what it may touch.
# `can` lists actions per resource, `only_if` adds conditions. Nothing else is allowed, and the boundary caps all of it.

locals {
  workflow_name = "${local.name}-change-approvals"
  workflow_arn  = "arn:aws:states:${var.region}:${var.aws_account_id}:stateMachine:${local.workflow_name}"

  read_settings = {
    actions   = ["dynamodb:Query"]
    resources = [module.tables["settings"].arn]
  }

  # What a function needs to ask the model, and nothing else of Bedrock.
  model_environment = {
    CHANGES_WORKFLOW_ARN = local.workflow_arn
    MODEL_ID             = var.model.id
    MODEL_INPUT_PRICE    = var.model.input_price
    MODEL_OUTPUT_PRICE   = var.model.output_price
    MODEL_EFFORT         = var.model.effort
  }
  propose_with_the_model = {
    StartApprovals = {
      actions   = ["states:StartExecution"]
      resources = [local.workflow_arn]
    }
    CallTheModel = {
      actions   = ["bedrock:InvokeModel"]
      resources = [local.model.profile_arn]
    }
    # The profile sends the call to a region. Calling the model around it is not allowed.
    CallTheModelThroughItsProfile = {
      actions   = ["bedrock:InvokeModel"]
      resources = local.model.foundation_arns
      only_if   = { "bedrock:InferenceProfileArn" = local.model.profile_arn }
    }
  }

  # The two of the intake of email, in TypeScript and from their own package.
  mail_functions = { for name, function in {
    mail = {
      handler  = "index.mail"
      settings = { memory_mb = try(var.mail_intake.memory_mb, 0), timeout_seconds = try(var.mail_intake.timeout_seconds, 0), reserved_concurrency = -1 }
      secrets  = local.mail_from_gmail ? ["gmail"] : []
      keys     = ["dynamodb", "s3", "sqs"]
      environment = merge(
        {
          MAIL_BUCKET    = one(module.mail_intake[*].bucket)
          MAIL_TABLE     = try(module.tables["mail"].name, null)
          JOBS_QUEUE_URL = module.jobs_queue.url
        },
        local.mail_from_gmail ? {
          GMAIL_SECRET_ARN = local.secret_arns["gmail"]
          GMAIL_TOPIC      = var.mail_intake.gmail.topic
        } : {},
      )
      can = { for what, allowed in {
        ReadSettings = local.read_settings
        ReadMail = {
          actions   = ["s3:GetObject"]
          resources = ["${try(module.mail_intake[0].bucket_arn, "")}/inbox/*"]
        }
        KeepMail = {
          actions   = ["s3:PutObject"]
          resources = ["${try(module.mail_intake[0].bucket_arn, "")}/mail/*"]
        }
        RememberMail = {
          actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
          resources = [try(module.tables["mail"].arn, "")]
        }
        QueueJobs = {
          actions   = ["sqs:SendMessage"]
          resources = [module.jobs_queue.arn]
        }
      } : what => allowed if !(what == "ReadMail" && !local.mail_from_ses) && !(what == "KeepMail" && !local.mail_from_gmail) }
    }

    # Open to the internet, like the ones of Slack. It only asks the other one to look.
    mail-notice = {
      handler  = "index.notice"
      settings = var.change_functions
      secrets  = []
      keys     = ["sqs"]
      environment = {
        INTAKE_QUEUE_URL = one(module.mail_queue[*].url)
        NOTICE_AUDIENCE  = "${module.api.endpoint}/mail/notice"
        NOTICE_ACCOUNT   = try(var.mail_intake.gmail.push_account, null)
      }
      can = {
        AskToLook = {
          actions   = ["sqs:SendMessage"]
          resources = [try(module.mail_queue[0].arn, "")]
        }
      }
    }
  } : name => function if name == "mail" ? local.mail : local.mail_from_gmail }

  # The one that talks can only read. What the caller said yes to is written by the other one, that
  # takes nothing but the id of the call.
  phone_functions = { for name, function in {
    phone = {
      handler  = "functions.answer_phone"
      settings = { memory_mb = try(var.phone.memory_mb, 0), timeout_seconds = 45, reserved_concurrency = -1 }
      secrets  = ["salesforce-read"]
      keys     = ["dynamodb", "sqs"]
      environment = merge(local.salesforce, local.model_environment, {
        SF_SECRET_ARN  = local.secret_arns["salesforce-read"]
        CALLS_TABLE    = try(module.tables["calls"].name, null)
        PHONE_WRITER   = "${local.phone_writer_arn}:live"
        JOBS_QUEUE_URL = module.jobs_queue.url
      })
      can = merge({ for what, allowed in local.propose_with_the_model : what => allowed if what != "StartApprovals" }, {
        ReadSettings = local.read_settings
        KeepCalls = {
          actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
          resources = [try(module.tables["calls"].arn, "")]
        }
        AskToWrite = {
          actions   = ["lambda:InvokeFunction"]
          resources = ["${local.phone_writer_arn}:live"]
        }
        QueueJobs = {
          actions   = ["sqs:SendMessage"]
          resources = [module.jobs_queue.arn]
        }
      })
    }

    phone-writer = {
      handler  = "change_functions.phone_writer"
      settings = var.change_functions
      secrets  = ["salesforce-write"]
      keys     = ["dynamodb"]
      environment = merge(local.salesforce, {
        SF_SECRET_ARN = local.secret_arns["salesforce-write"]
        CALLS_TABLE   = try(module.tables["calls"].name, null)
      })
      can = {
        ReadSettings = local.read_settings
        ReadCalls = {
          actions   = ["dynamodb:GetItem"]
          resources = [try(module.tables["calls"].arn, "")]
        }
      }
    }
  } : name => function if local.phone }
  phone_writer_arn = "arn:aws:lambda:${var.region}:${var.aws_account_id}:function:${local.name}-phone-writer"

  functions = merge(local.mail_functions, local.phone_functions, {
    mcp = {
      handler  = "functions.mcp"
      settings = var.mcp_function
      secrets  = ["salesforce-read"]
      keys     = ["dynamodb"]
      environment = merge(local.salesforce, local.model_environment, {
        SF_SECRET_ARN       = local.secret_arns["salesforce-read"]
        MCP_RESOURCE_URL    = "${module.api.endpoint}/mcp"
        MCP_ISSUER          = module.identity.issuer
        MCP_SCOPE           = module.identity.read_scope
        MCP_ALLOWED_CLIENTS = join(",", local.assistant_clients)
      })
      can = merge(local.propose_with_the_model, {
        ReadSettings = local.read_settings
        FollowApprovals = {
          actions   = ["states:DescribeExecution"]
          resources = ["${replace(local.workflow_arn, ":stateMachine:", ":execution:")}:*"]
        }
      })
    }

    jobs = {
      handler  = "functions.jobs"
      settings = var.jobs_function
      secrets  = concat(["salesforce-read", "slack"], var.stripe ? ["stripe"] : [])
      keys     = ["dynamodb", "sqs"]
      environment = merge(local.salesforce, local.model_environment, var.stripe ? { STRIPE_SECRET_ARN = local.secret_arns["stripe"] } : {}, local.phone ? { CALLS_TABLE = module.tables["calls"].name } : {}, {
        SF_SECRET_ARN    = local.secret_arns["salesforce-read"]
        SLACK_SECRET_ARN = local.secret_arns["slack"]
        DELIVERIES_TABLE = module.tables["deliveries"].name
        PROPOSALS_TABLE  = module.tables["proposals"].name
        PROSPECTS_TABLE  = module.tables["prospects"].name
        JOBS_QUEUE_URL   = module.jobs_queue.url
      })
      can = merge(local.propose_with_the_model, {
        ReadSettings = local.read_settings
        RememberProspects = {
          actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
          resources = [module.tables["prospects"].arn]
        }
        }, local.phone ? {
        ReadCalls = {
          actions   = ["dynamodb:GetItem"]
          resources = [module.tables["calls"].arn]
        }
        } : {}, {
        # How each draft ended, and what the model cost. The action accepts no resource.
        ReadDecisions = {
          actions   = ["dynamodb:GetItem"]
          resources = [module.tables["proposals"].arn]
        }
        ReadCosts = {
          actions   = ["cloudwatch:GetMetricStatistics"]
          resources = ["*"]
        }
        RememberMessages = {
          actions   = ["dynamodb:DeleteItem", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
          resources = [module.tables["deliveries"].arn]
        }
        QueueJobs = {
          actions   = ["sqs:SendMessage"]
          resources = [module.jobs_queue.arn]
        }
      })
    }

    approvals = {
      handler  = "change_functions.approvals"
      settings = var.change_functions
      secrets  = ["slack"]
      keys     = ["dynamodb"]
      environment = {
        SLACK_SECRET_ARN = local.secret_arns["slack"]
        PROPOSALS_TABLE  = module.tables["proposals"].name
        USER_POOL_ID     = module.identity.user_pool.id
      }
      can = {
        ReadSettings = local.read_settings
        KeepProposals = {
          actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
          resources = [module.tables["proposals"].arn]
        }
        LookUpPeople = {
          actions   = ["cognito-idp:AdminGetUser"]
          resources = [module.identity.user_pool.arn]
        }
      }
    }

    # Open to the internet, so it holds no credential for Slack or Salesforce.
    decision = {
      handler  = "change_functions.decision"
      settings = var.change_functions
      secrets  = ["slack-signing"]
      keys     = ["dynamodb"]
      environment = {
        SLACK_SIGNING_SECRET_ARN = local.secret_arns["slack-signing"]
        PROPOSALS_TABLE          = module.tables["proposals"].name
      }
      can = {
        ReadSettings = local.read_settings
        Decide = {
          actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
          resources = [module.tables["proposals"].arn]
        }
        # A task token names its own task. The action accepts no resource.
        AnswerWorkflow = {
          actions   = ["states:SendTaskSuccess"]
          resources = ["*"]
        }
      }
    }

    # Open to the internet too. It only checks that Slack sent it and puts it in the queue.
    questions = {
      handler  = "functions.questions"
      settings = var.change_functions
      secrets  = ["slack-signing"]
      keys     = ["sqs"]
      environment = {
        SLACK_SIGNING_SECRET_ARN = local.secret_arns["slack-signing"]
        JOBS_QUEUE_URL           = module.jobs_queue.url
      }
      can = {
        QueueJobs = {
          actions   = ["sqs:SendMessage"]
          resources = [module.jobs_queue.arn]
        }
      }
    }

    # The only function that can read the credential with write access.
    writer = {
      handler  = "change_functions.writer"
      settings = var.change_functions
      secrets  = ["salesforce-write"]
      keys     = ["dynamodb"]
      environment = merge(local.salesforce, {
        SF_SECRET_ARN   = local.secret_arns["salesforce-write"]
        PROPOSALS_TABLE = module.tables["proposals"].name
      })
      can = {
        CheckApproval = {
          actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
          resources = [module.tables["proposals"].arn]
        }
      }
    }

    archive = {
      handler     = "change_functions.archive"
      settings    = var.change_functions
      secrets     = []
      keys        = ["dynamodb", "s3"]
      environment = { AUDIT_BUCKET = module.audit.name }
      can = {
        ReadChanges = {
          actions   = ["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator"]
          resources = [module.tables["proposals"].stream_arn]
        }
        FindStream = {
          actions   = ["dynamodb:ListStreams"]
          resources = ["*"]
        }
        AddToArchive = {
          actions   = ["s3:PutObject"]
          resources = ["${module.audit.arn}/changes/*"]
        }
      }
    }

    settings = {
      handler  = "settings_page.handler"
      settings = var.change_functions
      secrets  = []
      keys     = ["dynamodb"]
      environment = {
        SIGN_IN_URL  = module.identity.sign_in_url
        CLIENT_ID    = module.identity.client_ids["settings-page"]
        USER_POOL_ID = module.identity.user_pool.id
      }
      can = {
        # It can add a version, not edit or delete one.
        KeepSettings = {
          actions   = ["dynamodb:PutItem", "dynamodb:Query"]
          resources = [module.tables["settings"].arn]
        }
        LookUpPeople = {
          actions   = ["cognito-idp:AdminGetUser"]
          resources = [module.identity.user_pool.arn]
        }
      }
    }
  })
}

data "aws_iam_policy_document" "function" {
  #checkov:skip=CKV_AWS_356:The actions with a wildcard do not accept a resource, see above
  #checkov:skip=CKV_AWS_111:Same reason
  for_each = local.functions

  dynamic "statement" {
    for_each = each.value.can
    content {
      sid       = statement.key
      actions   = statement.value.actions
      resources = statement.value.resources
      dynamic "condition" {
        for_each = try(statement.value.only_if, {})
        content {
          test     = "StringEquals"
          variable = condition.key
          values   = [condition.value]
        }
      }
    }
  }

  statement {
    sid       = "UseKeyThroughServices"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [module.encryption.key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = [for service in each.value.keys : "${service}.${var.region}.amazonaws.com"]
    }
  }
}

module "functions" {
  source   = "./modules/function"
  for_each = local.functions

  name                 = "${local.name}-${each.key}"
  region               = var.region
  account_id           = var.aws_account_id
  image_uri            = "${module.registry.repository_url}:${var.image_tag}"
  kms_key_arn          = module.encryption.key_arn
  permissions_boundary = module.boundary.arn
  log_retention_days   = var.log_retention_days

  # What is not in Python is in the package of the intake.
  package      = contains(keys(local.mail_functions), each.key) ? var.mail_intake.package : null
  handler      = contains(keys(local.mail_functions), each.key) ? each.value.handler : "salesforce_fde.${each.value.handler}"
  settings     = each.value.settings
  secret_arns  = [for name in each.value.secrets : local.secret_arns[name]]
  extra_policy = data.aws_iam_policy_document.function[each.key].json

  environment = merge(each.value.environment, {
    METRICS_NAMESPACE = local.metrics
    SETTINGS_TABLE    = module.tables["settings"].name
  })

  queue = each.key == "jobs" ? {
    arn             = module.jobs_queue.arn
    max_concurrency = var.jobs_function.max_concurrency
    } : each.key == "mail" ? {
    arn             = module.mail_queue[0].arn
    max_concurrency = 2
  } : null
  stream = each.key != "archive" ? null : { arn = module.tables["proposals"].stream_arn }
}
