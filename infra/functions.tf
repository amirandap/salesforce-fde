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

  functions = {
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
      secrets  = ["salesforce-read", "slack"]
      keys     = ["dynamodb", "sqs"]
      environment = merge(local.salesforce, local.model_environment, {
        SF_SECRET_ARN    = local.secret_arns["salesforce-read"]
        SLACK_SECRET_ARN = local.secret_arns["slack"]
        DELIVERIES_TABLE = module.tables["deliveries"].name
        JOBS_QUEUE_URL   = module.jobs_queue.url
      })
      can = merge(local.propose_with_the_model, {
        ReadSettings = local.read_settings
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
  }
}

data "aws_iam_policy_document" "function" {
  #checkov:skip=CKV_AWS_356:The two actions with a wildcard do not accept a resource, see above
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

  handler      = "salesforce_fde.${each.value.handler}"
  settings     = each.value.settings
  secret_arns  = [for name in each.value.secrets : local.secret_arns[name]]
  extra_policy = data.aws_iam_policy_document.function[each.key].json

  environment = merge(each.value.environment, {
    METRICS_NAMESPACE = local.metrics
    SETTINGS_TABLE    = module.tables["settings"].name
  })

  queue = each.key != "jobs" ? null : {
    arn             = module.jobs_queue.arn
    max_concurrency = var.jobs_function.max_concurrency
  }
  stream = each.key != "archive" ? null : { arn = module.tables["proposals"].stream_arn }
}
