variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "kms_key_arn" { type = string }

variable "model_arns" {
  description = "The only model any role can call, as inference profile and foundation model."
  type        = list(string)
}

variable "reads_mail" {
  description = "Whether the intake of email is deployed."
  type        = bool
  default     = false
}

variable "speaks" {
  description = "Whether the phone is answered."
  type        = bool
  default     = false
}

variable "speech_arn" {
  description = "Speech to speech model of the phone, if it uses one."
  type        = string
  default     = null
}

locals {
  here = "${var.region}:${var.account_id}"
}

# The most any role of this project can ever do, whatever its own policy says.
# A role gets what appears in both. Services join this list when a function needs them.
data "aws_iam_policy_document" "this" {
  #checkov:skip=CKV_AWS_356:X-Ray, log delivery, alarms and task answers do not support resource level permissions
  #checkov:skip=CKV_AWS_111:Same reason

  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.here}:log-group:/aws/lambda/${var.name}-*"]
  }

  statement {
    sid       = "ReadProjectSecrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = ["arn:aws:secretsmanager:${local.here}:secret:${var.name}/*"]
  }

  statement {
    sid = "UseProjectQueues"
    actions = [
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes",
      "sqs:ReceiveMessage",
      "sqs:SendMessage",
    ]
    resources = ["arn:aws:sqs:${local.here}:${var.name}-*"]
  }

  statement {
    sid = "UseProjectTables"
    actions = [
      "dynamodb:DeleteItem",
      "dynamodb:DescribeStream",
      "dynamodb:GetItem",
      "dynamodb:GetRecords",
      "dynamodb:GetShardIterator",
      "dynamodb:PutItem",
      "dynamodb:Query",
      "dynamodb:UpdateItem",
    ]
    resources = [
      "arn:aws:dynamodb:${local.here}:table/${var.name}-*",
      "arn:aws:dynamodb:${local.here}:table/${var.name}-*/stream/*",
    ]
  }

  statement {
    sid       = "WriteAudit"
    actions   = ["s3:PutObject"]
    resources = ["arn:aws:s3:::${var.name}-audit-${var.account_id}/*"]
  }

  statement {
    sid     = "KeepEvalResults"
    actions = ["s3:GetObject", "s3:ListBucket", "s3:PutObject"]
    resources = [
      "arn:aws:s3:::${var.name}-evals-${var.account_id}",
      "arn:aws:s3:::${var.name}-evals-${var.account_id}/*",
    ]
  }

  statement {
    sid       = "KeepRuns"
    actions   = ["firehose:PutRecord", "firehose:PutRecordBatch"]
    resources = ["arn:aws:firehose:${local.here}:deliverystream/${var.name}-*"]
  }

  statement {
    sid = "DeliverRuns"
    actions = [
      "s3:AbortMultipartUpload",
      "s3:GetBucketLocation",
      "s3:ListBucketMultipartUploads",
    ]
    resources = [
      "arn:aws:s3:::${var.name}-evals-${var.account_id}",
      "arn:aws:s3:::${var.name}-evals-${var.account_id}/runs*",
    ]
  }

  statement {
    sid     = "AuditTheModel"
    actions = ["s3:GetObject", "s3:ListBucket"]
    resources = [
      "arn:aws:s3:::${var.name}-model-log-${var.account_id}",
      "arn:aws:s3:::${var.name}-model-log-${var.account_id}/*",
    ]
  }

  dynamic "statement" {
    for_each = var.reads_mail ? [1] : []
    content {
      sid       = "KeepMail"
      actions   = ["s3:GetObject", "s3:PutObject"]
      resources = ["arn:aws:s3:::${var.name}-mail-${var.account_id}/*"]
    }
  }

  dynamic "statement" {
    for_each = var.speaks ? [1] : []
    content {
      sid       = "Speak"
      actions   = ["polly:SynthesizeSpeech"]
      resources = ["*"]
    }
  }

  dynamic "statement" {
    for_each = var.speech_arn == null ? [] : [1]
    content {
      sid       = "SpeakWithTheModel"
      actions   = ["bedrock:InvokeModel", "bedrock:InvokeModelWithBidirectionalStream"]
      resources = [var.speech_arn]
    }
  }

  statement {
    sid       = "CallTheModel"
    actions   = ["bedrock:InvokeModel"]
    resources = var.model_arns
  }

  statement {
    sid = "MoveTrafficInRelease"
    actions = [
      "lambda:GetAlias",
      "lambda:GetProvisionedConcurrencyConfig",
      "lambda:UpdateAlias",
    ]
    resources = ["arn:aws:lambda:${local.here}:function:${var.name}-*"]
  }

  statement {
    sid     = "RunApprovals"
    actions = ["lambda:InvokeFunction", "states:DescribeExecution", "states:StartExecution"]
    resources = [
      "arn:aws:lambda:${local.here}:function:${var.name}-*",
      "arn:aws:states:${local.here}:execution:${var.name}-*",
      "arn:aws:states:${local.here}:stateMachine:${var.name}-*",
    ]
  }

  statement {
    sid       = "LookUpPeople"
    actions   = ["cognito-idp:AdminGetUser"]
    resources = ["arn:aws:cognito-idp:${local.here}:userpool/*"]
  }

  # None of these can be limited to one resource.
  statement {
    sid = "AnswerTasksAndDeliverLogs"
    actions = [
      "cloudwatch:DescribeAlarms",
      "cloudwatch:GetMetricStatistics",
      "dynamodb:ListStreams",
      "logs:CreateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:DescribeLogGroups",
      "logs:DescribeResourcePolicies",
      "logs:GetLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:UpdateLogDelivery",
      "states:SendTaskSuccess",
      "xray:GetSamplingRules",
      "xray:GetSamplingTargets",
    ]
    resources = ["*"]
  }

  statement {
    sid       = "UseProjectKey"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [var.kms_key_arn]
  }

  statement {
    sid       = "SendTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_policy" "this" {
  name        = "${var.name}-boundary"
  description = "Upper limit for every role of ${var.name}"
  policy      = data.aws_iam_policy_document.this.json
}

output "arn" {
  value = aws_iam_policy.this.arn
}
