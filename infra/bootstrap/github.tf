# Lets GitHub Actions in without a stored key: each job trades its own token for an hour of one
# role. Every environment has two roles, and each answers to a single GitHub environment:
#
#   <environment>-check   reads what exists, to show what a release would change
#   <environment>         applies it, after whoever protects that GitHub environment says yes

variable "github" {
  description = "Repository that deploys. The ids are in https://api.github.com/repos/OWNER/NAME."
  type = object({
    owner         = string
    owner_id      = string
    repository    = string
    repository_id = string
  })
  default = null

  validation {
    condition     = var.github == null || can(tonumber(var.github.owner_id) + tonumber(var.github.repository_id))
    error_message = "github.owner_id and github.repository_id are numbers."
  }
}

variable "answers_phone" {
  description = "Whether any environment answers the phone. Lets the release manage Amazon Connect and Lex."
  type        = bool
  default     = false
}

variable "receives_mail" {
  description = "Let the roles that apply change the rules of SES that receive email. IAM cannot limit it to one rule."
  type        = bool
  default     = false
}

variable "environments" {
  description = "Environments that GitHub deploys to in this account."
  type        = set(string)
  default     = ["dev"]

  validation {
    condition     = length(setsubtract(var.environments, ["dev", "staging", "prod"])) == 0
    error_message = "environments can hold dev, staging and prod."
  }
}

locals {
  issuer  = "token.actions.githubusercontent.com"
  release = var.github == null ? toset([]) : var.environments
  here    = "${var.region}:${var.aws_account_id}"

  # The ids stay the same if the repository or its owner changes name, or someone takes the old one.
  subject = var.github == null ? "" : "repo:${var.github.owner}@${var.github.owner_id}/${var.github.repository}@${var.github.repository_id}:environment"

  roles = merge([
    for environment in local.release : {
      "${environment}-plan"  = { environment = environment, job = "${environment}-check" }
      "${environment}-apply" = { environment = environment, job = environment }
    }
  ]...)

  # What belongs to one environment. Everything this project creates starts with its name.
  owned = {
    for environment in local.release : environment => [
      for arn in [
        "arn:aws:athena:${local.here}:workgroup/NAME-*",
        "arn:aws:budgets::${var.aws_account_id}:budget/NAME-*",
        "arn:aws:cloudwatch::${var.aws_account_id}:dashboard/NAME",
        "arn:aws:cloudwatch:${local.here}:alarm:NAME-*",
        "arn:aws:codedeploy:${local.here}:application:NAME",
        "arn:aws:codedeploy:${local.here}:deploymentgroup:NAME/*",
        "arn:aws:dynamodb:${local.here}:table/NAME-*",
        "arn:aws:ecr:${local.here}:repository/NAME",
        "arn:aws:firehose:${local.here}:deliverystream/NAME-*",
        "arn:aws:glue:${local.here}:catalog",
        "arn:aws:glue:${local.here}:database/${replace("${var.name_prefix}-${environment}", "-", "_")}_*",
        "arn:aws:glue:${local.here}:table/${replace("${var.name_prefix}-${environment}", "-", "_")}_*/*",
        "arn:aws:glue:${local.here}:userDefinedFunction/${replace("${var.name_prefix}-${environment}", "-", "_")}_*/*",
        "arn:aws:lambda:${local.here}:function:NAME-*",
        "arn:aws:logs:${local.here}:log-group:/aws/apigateway/NAME*",
        "arn:aws:logs:${local.here}:log-group:/aws/lambda/NAME-*",
        "arn:aws:logs:${local.here}:log-group:/aws/vendedlogs/states/NAME-*",
        "arn:aws:s3:::NAME-*",
        "arn:aws:scheduler:${local.here}:schedule-group/NAME",
        "arn:aws:scheduler:${local.here}:schedule/NAME/*",
        "arn:aws:secretsmanager:${local.here}:secret:NAME/*",
        "arn:aws:sns:${local.here}:NAME-*",
        "arn:aws:sqs:${local.here}:NAME-*",
        "arn:aws:states:${local.here}:stateMachine:NAME-*",
      ] : replace(arn, "NAME", "${var.name_prefix}-${environment}")
    ]
  }
}

resource "aws_iam_openid_connect_provider" "github" {
  count = var.github == null ? 0 : 1

  url            = "https://${local.issuer}"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "assume" {
  for_each = local.roles

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github[0].arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.issuer}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.issuer}:sub"
      values   = ["${local.subject}:${each.value.job}"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.issuer}:ref"
      values   = ["refs/heads/main"]
    }
  }
}

# The names start with the project and "github", which is outside what an apply role can touch. So
# a release cannot give itself more permissions.
resource "aws_iam_role" "github" {
  for_each = local.roles

  name                 = "${var.name_prefix}-github-${each.key}"
  assume_role_policy   = data.aws_iam_policy_document.assume[each.key].json
  max_session_duration = 3600
}

resource "aws_iam_policy" "look" {
  for_each = local.release

  name        = "${var.name_prefix}-github-${each.key}-look"
  description = "Read the configuration and the state of ${each.key}"
  policy      = data.aws_iam_policy_document.look[each.key].json
}

resource "aws_iam_role_policy_attachment" "look" {
  for_each = local.roles

  role       = aws_iam_role.github[each.key].name
  policy_arn = aws_iam_policy.look[each.value.environment].arn
}

resource "aws_iam_role_policy" "change" {
  for_each = local.release

  name   = "change"
  role   = aws_iam_role.github["${each.key}-apply"].id
  policy = data.aws_iam_policy_document.change[each.key].json
}

# Configuration of the account, never what is stored: no table items, secrets, messages or logs.
data "aws_iam_policy_document" "look" {
  #checkov:skip=CKV_AWS_356:Listing and describing do not support resource level permissions everywhere
  for_each = local.release

  statement {
    sid = "ReadConfiguration"
    actions = [
      "athena:GetNamedQuery",
      "cloudformation:DescribeStacks",
      "cloudformation:GetTemplate",
      "athena:GetWorkGroup",
      "athena:ListTagsForResource",
      "bedrock:GetModelInvocationLoggingConfiguration",
      "budgets:ListTagsForResource",
      "budgets:ViewBudget",
      "cloudwatch:DescribeAlarms",
      "cloudwatch:GetDashboard",
      "cloudwatch:ListTagsForResource",
      "codedeploy:GetApplication",
      "codedeploy:GetDeploymentGroup",
      "codedeploy:ListTagsForResource",
      "cognito-idp:DescribeResourceServer",
      "cognito-idp:DescribeUserPool",
      "cognito-idp:DescribeUserPoolClient",
      "cognito-idp:DescribeUserPoolDomain",
      "cognito-idp:GetGroup",
      "cognito-idp:GetUserPoolMfaConfig",
      "dynamodb:DescribeContinuousBackups",
      "dynamodb:DescribeTable",
      "dynamodb:DescribeTimeToLive",
      "dynamodb:ListTagsOfResource",
      "connect:DescribeContactFlow",
      "connect:ListLambdaFunctions",
      "ecr:DescribeRepositories",
      "ecr:GetLifecyclePolicy",
      "ecr:GetRepositoryPolicy",
      "ecr:ListTagsForResource",
      "events:DescribeRule",
      "events:ListTagsForResource",
      "events:ListTargetsByRule",
      "firehose:DescribeDeliveryStream",
      "firehose:ListTagsForDeliveryStream",
      "glue:GetDatabase",
      "glue:GetTable",
      "glue:GetTags",
      "iam:GetPolicy",
      "iam:GetPolicyVersion",
      "iam:GetRole",
      "iam:GetRolePolicy",
      "iam:ListAttachedRolePolicies",
      "iam:ListPolicyVersions",
      "iam:ListRolePolicies",
      "kms:DescribeKey",
      "kms:GetKeyPolicy",
      "kms:GetKeyRotationStatus",
      "kms:ListAliases",
      "kms:ListResourceTags",
      "lambda:GetAlias",
      "lambda:GetEventSourceMapping",
      "lambda:GetFunction",
      "lambda:GetFunctionCodeSigningConfig",
      "lambda:GetFunctionConcurrency",
      "lambda:GetFunctionConfiguration",
      "lambda:GetPolicy",
      "lambda:ListTags",
      "lambda:ListVersionsByFunction",
      "logs:DescribeLogGroups",
      "logs:DescribeSubscriptionFilters",
      "logs:ListTagsForResource",
      "s3:GetAccelerateConfiguration",
      "s3:GetBucketAcl",
      "s3:GetBucketCORS",
      "s3:GetBucketLogging",
      "s3:GetBucketObjectLockConfiguration",
      "s3:GetBucketPolicy",
      "s3:GetBucketPublicAccessBlock",
      "s3:GetBucketRequestPayment",
      "s3:GetBucketTagging",
      "s3:GetBucketVersioning",
      "s3:GetBucketWebsite",
      "s3:GetEncryptionConfiguration",
      "s3:GetLifecycleConfiguration",
      "s3:GetReplicationConfiguration",
      "s3:ListBucket",
      "scheduler:GetSchedule",
      "scheduler:GetScheduleGroup",
      "scheduler:ListTagsForResource",
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetResourcePolicy",
      "ses:DescribeReceiptRule",
      "ses:DescribeReceiptRuleSet",
      "sns:GetSubscriptionAttributes",
      "sns:GetTopicAttributes",
      "sns:ListTagsForResource",
      "sqs:GetQueueAttributes",
      "sqs:GetQueueUrl",
      "sqs:ListQueueTags",
      "states:DescribeStateMachine",
      "states:ListStateMachineVersions",
      "states:ListTagsForResource",
      "states:ValidateStateMachineDefinition",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "ReadApi"
    actions   = ["apigateway:GET"]
    resources = ["arn:aws:apigateway:${var.region}::/apis*", "arn:aws:apigateway:${var.region}::/tags/*"]
  }

  statement {
    sid       = "ReadState"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.state.arn}/${var.name_prefix}/${each.key}/*"]
  }

  statement {
    sid       = "DecryptState"
    actions   = ["kms:Decrypt"]
    resources = [aws_kms_key.state.arn]
  }
}

# Two limits worth knowing. An apply role decides what code the functions run, so whoever can use
# it can do what they do. And it manages the boundary, so the boundary guards against mistakes in
# a role, not against this one. The approval in GitHub is what protects both.
data "aws_iam_policy_document" "change" {
  #checkov:skip=CKV_AWS_109:Creates the roles of the environment, always under its boundary
  #checkov:skip=CKV_AWS_111:Resources without a name of their own are limited by tag
  #checkov:skip=CKV_AWS_356:Same reason
  #checkov:skip=CKV2_AWS_40:The actions on IAM are listed one by one
  for_each = local.release

  statement {
    sid = "ManageWhatHasItsName"
    actions = [
      "athena:*",
      "budgets:*",
      "cloudwatch:*",
      "codedeploy:*",
      "dynamodb:*",
      "ecr:*",
      "firehose:*",
      "glue:*",
      "lambda:*",
      "logs:*",
      "s3:*",
      "scheduler:*",
      "secretsmanager:*",
      "sns:*",
      "sqs:*",
      "states:*",
    ]
    resources = local.owned[each.key]
  }

  statement {
    sid    = "LeaveTheContentsAlone"
    effect = "Deny"
    actions = [
      "dynamodb:BatchGetItem",
      "dynamodb:BatchWriteItem",
      "dynamodb:DeleteItem",
      "dynamodb:GetItem",
      "dynamodb:PutItem",
      "dynamodb:Query",
      "dynamodb:Scan",
      "dynamodb:UpdateItem",
      "logs:FilterLogEvents",
      "logs:GetLogEvents",
      "logs:StartQuery",
      "s3:BypassGovernanceRetention",
      "s3:DeleteObject",
      "s3:DeleteObjectVersion",
      "s3:GetObject",
      "s3:GetObjectVersion",
      "s3:PutObject",
      "secretsmanager:GetSecretValue",
      "secretsmanager:PutSecretValue",
      "sqs:ReceiveMessage",
      "sqs:SendMessage",
      "states:SendTaskSuccess",
      "states:StartExecution",
    ]
    resources = local.owned[each.key]
  }

  statement {
    sid     = "WriteState"
    actions = ["s3:DeleteObject", "s3:PutObject"]
    resources = [
      "${aws_s3_bucket.state.arn}/${var.name_prefix}/${each.key}/*",
    ]
  }

  statement {
    sid       = "EncryptState"
    actions   = ["kms:GenerateDataKey"]
    resources = [aws_kms_key.state.arn]
  }

  # Keys and user pools get their name from AWS, so what tells environments apart is a tag that
  # Terraform puts on everything.
  statement {
    sid       = "CreateTagged"
    actions   = ["cognito-idp:CreateUserPool", "kms:CreateKey", "kms:TagResource"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/Project"
      values   = [var.name_prefix]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:RequestTag/Environment"
      values   = [each.key]
    }
  }

  statement {
    sid = "ManageTagged"
    actions = [
      "cognito-idp:*",
      "kms:CreateAlias",
      "kms:CreateGrant",
      "kms:Decrypt",
      "kms:DeleteAlias",
      "kms:EnableKeyRotation",
      "kms:Encrypt",
      "kms:GenerateDataKey*",
      "kms:PutKeyPolicy",
      "kms:RetireGrant",
      "kms:ScheduleKeyDeletion",
      "kms:TagResource",
      "kms:UntagResource",
      "kms:UpdateAlias",
      "kms:UpdateKeyDescription",
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/Project"
      values   = [var.name_prefix]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceTag/Environment"
      values   = [each.key]
    }
  }

  statement {
    sid       = "NameTheKey"
    actions   = ["kms:CreateAlias", "kms:DeleteAlias", "kms:UpdateAlias"]
    resources = ["arn:aws:kms:${local.here}:alias/${var.name_prefix}-${each.key}"]
  }

  # An API also gets its name from AWS. This covers every HTTP API of the region.
  statement {
    sid = "ManageApi"
    actions = [
      "apigateway:DELETE",
      "apigateway:PATCH",
      "apigateway:POST",
      "apigateway:PUT",
      "apigateway:TagResource",
    ]
    resources = ["arn:aws:apigateway:${var.region}::/apis*", "arn:aws:apigateway:${var.region}::/tags/*"]
  }

  statement {
    sid = "ConnectQueuesAndStreams"
    actions = [
      "lambda:CreateEventSourceMapping",
      "lambda:DeleteEventSourceMapping",
      "lambda:UpdateEventSourceMapping",
    ]
    resources = ["*"]
    condition {
      test     = "ArnLike"
      variable = "lambda:FunctionArn"
      values   = ["arn:aws:lambda:${local.here}:function:${var.name_prefix}-${each.key}-*"]
    }
  }

  statement {
    sid = "NoResourceToName"
    actions = [
      "bedrock:DeleteModelInvocationLoggingConfiguration",
      "bedrock:PutModelInvocationLoggingConfiguration",
      "codedeploy:GetDeploymentConfig",
      "ecr:GetAuthorizationToken",
      "lambda:TagResource",
      "logs:CreateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:DescribeResourcePolicies",
      "logs:GetLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:UpdateLogDelivery",
      "sns:SetSubscriptionAttributes",
      "sns:Unsubscribe",
    ]
    resources = ["*"]
  }

  # Connect writes in its own role which bots and functions it may call, in the name of whoever asks.
  dynamic "statement" {
    for_each = var.answers_phone ? [1] : []
    content {
      sid       = "LetConnectCallThem"
      actions   = ["iam:PutRolePolicy"]
      resources = ["arn:aws:iam::${var.aws_account_id}:role/aws-service-role/connect.amazonaws.com/AWSServiceRoleForAmazonConnect*"]
    }
  }

  # The flow and the bot get their names from AWS, so this covers the ones of the whole region.
  dynamic "statement" {
    for_each = var.answers_phone ? [1] : []
    content {
      sid = "AnswerThePhone"
      actions = [
        "connect:AssociateBot",
        "connect:AssociateLambdaFunction",
        "connect:CreateContactFlow",
        "connect:CreateIntegrationAssociation",
        "connect:DeleteContactFlow",
        "connect:DeleteIntegrationAssociation",
        "connect:Describe*",
        "connect:DisassociateBot",
        "connect:DisassociateLambdaFunction",
        "connect:List*",
        "connect:TagResource",
        "connect:UntagResource",
        "connect:UpdateContactFlowContent",
        "connect:UpdateContactFlowMetadata",
        "lex:*",
      ]
      resources = ["arn:aws:connect:${local.here}:instance/*", "arn:aws:lex:${local.here}:bot/*", "arn:aws:lex:${local.here}:bot-alias/*"]
    }
  }

  dynamic "statement" {
    for_each = var.answers_phone ? [1] : []
    content {
      sid     = "AnswerThePhoneWithItsName"
      actions = ["cloudformation:*", "events:*"]
      resources = [
        "arn:aws:cloudformation:${local.here}:stack/${var.name_prefix}-${each.key}-*",
        "arn:aws:events:${local.here}:rule/${var.name_prefix}-${each.key}-*",
      ]
    }
  }

  dynamic "statement" {
    for_each = var.receives_mail ? [1] : []
    content {
      sid = "ReceiveMail"
      actions = [
        "ses:CreateReceiptRule",
        "ses:DeleteReceiptRule",
        "ses:SetReceiptRulePosition",
        "ses:UpdateReceiptRule",
      ]
      resources = ["*"]
    }
  }

  statement {
    sid = "GivePermissionsUnderTheBoundary"
    actions = [
      "iam:CreateRole",
      "iam:PutRolePermissionsBoundary",
      "iam:PutRolePolicy",
    ]
    resources = ["arn:aws:iam::${var.aws_account_id}:role/${var.name_prefix}-${each.key}-*"]
    condition {
      test     = "StringEquals"
      variable = "iam:PermissionsBoundary"
      values   = ["arn:aws:iam::${var.aws_account_id}:policy/${var.name_prefix}-${each.key}-boundary"]
    }
  }

  statement {
    sid = "ManageRoles"
    actions = [
      "iam:DeleteRole",
      "iam:DeleteRolePolicy",
      "iam:ListInstanceProfilesForRole",
      "iam:TagRole",
      "iam:UntagRole",
      "iam:UpdateAssumeRolePolicy",
      "iam:UpdateRole",
    ]
    resources = ["arn:aws:iam::${var.aws_account_id}:role/${var.name_prefix}-${each.key}-*"]
  }

  statement {
    sid = "ManageTheBoundary"
    actions = [
      "iam:CreatePolicy",
      "iam:CreatePolicyVersion",
      "iam:DeletePolicy",
      "iam:DeletePolicyVersion",
      "iam:TagPolicy",
    ]
    resources = ["arn:aws:iam::${var.aws_account_id}:policy/${var.name_prefix}-${each.key}-boundary"]
  }

  statement {
    sid       = "HandRolesToTheirServices"
    actions   = ["iam:PassRole"]
    resources = ["arn:aws:iam::${var.aws_account_id}:role/${var.name_prefix}-${each.key}-*"]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values = concat([
        "codedeploy.amazonaws.com",
        "firehose.amazonaws.com",
        "lambda.amazonaws.com",
        "logs.amazonaws.com",
        "scheduler.amazonaws.com",
        "states.amazonaws.com",
      ], var.answers_phone ? ["lexv2.amazonaws.com"] : [])
    }
  }
}

output "github_roles" {
  description = "Role of each GitHub environment."
  value       = { for name, role in local.roles : role.job => aws_iam_role.github[name].arn }
}
