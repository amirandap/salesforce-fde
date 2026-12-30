variable "name" { type = string }
variable "account_id" { type = string }
variable "region" { type = string }
variable "kms_key_arn" { type = string }
variable "permissions_boundary" { type = string }
variable "log_retention_days" { type = number }
variable "approvals_function_arn" { type = string }
variable "writer_function_arn" { type = string }

variable "table" {
  type = object({
    name = string
    arn  = string
  })
}

locals {
  passing_errors = [
    "Lambda.ClientExecutionTimeoutException",
    "Lambda.ServiceException",
    "Lambda.AWSLambdaException",
    "Lambda.SdkClientException",
    "Lambda.TooManyRequestsException",
  ]

  # The two ways a proposal ends without anyone's decision being carried out.
  mark = {
    for status in ["expired", "failed"] : status => {
      Type     = "Task"
      Resource = "arn:aws:states:::dynamodb:updateItem"
      Parameters = {
        TableName                = var.table.name
        Key                      = { id = { "S.$" = "$.proposal.id" } }
        UpdateExpression         = "SET #status = :status, updated_at = :now"
        ConditionExpression      = "attribute_exists(id)"
        ExpressionAttributeNames = { "#status" = "status" }
        ExpressionAttributeValues = {
          ":status" = { S = status }
          ":now"    = { "S.$" = "$$.State.EnteredTime" }
        }
      }
      ResultSelector = { status = status }
      ResultPath     = "$.result"
      Retry          = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 1, MaxAttempts = 3, BackoffRate = 2 }]
      # There is no item to mark when asking failed before saving it.
      Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.unsaved", Next = "NeverAsked" }]
      Next  = "Report"
    }
  }

  definition = {
    Comment = "Holds a change to Salesforce until a person approves it"
    StartAt = "AskForApproval"
    States = {
      AskForApproval = {
        Type               = "Task"
        Resource           = "arn:aws:states:::lambda:invoke.waitForTaskToken"
        TimeoutSecondsPath = "$.wait_seconds"
        Parameters = {
          FunctionName = var.approvals_function_arn
          Payload = {
            "proposal.$"   = "$.proposal"
            "task_token.$" = "$$.Task.Token"
          }
        }
        ResultPath = "$.decision"
        Retry = [
          { ErrorEquals = ["States.Timeout"], MaxAttempts = 0 },
          { ErrorEquals = concat(local.passing_errors, ["SlackError", "ClientError"]), IntervalSeconds = 5, MaxAttempts = 4, BackoffRate = 2, JitterStrategy = "FULL" },
        ]
        Catch = [
          { ErrorEquals = ["States.Timeout"], ResultPath = "$.error", Next = "MarkExpired" },
          { ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "MarkFailed" },
        ]
        Next = "Decided"
      }

      Decided = {
        Type    = "Choice"
        Choices = [{ Variable = "$.decision.status", StringEquals = "approved", Next = "ApplyChange" }]
        Default = "Rejected"
      }

      Rejected = {
        Type       = "Pass"
        Result     = { status = "rejected" }
        ResultPath = "$.result"
        Next       = "Report"
      }

      # Gets only the id. The writer reads the approval and the change from the table.
      ApplyChange = {
        Type     = "Task"
        Resource = "arn:aws:states:::lambda:invoke"
        Parameters = {
          FunctionName = var.writer_function_arn
          Payload      = { "id.$" = "$.proposal.id" }
        }
        ResultSelector = { "status.$" = "$.Payload.status" }
        ResultPath     = "$.result"
        TimeoutSeconds = 120
        Retry = [
          { ErrorEquals = ["PermissionError"], MaxAttempts = 0 },
          { ErrorEquals = ["States.ALL"], IntervalSeconds = 10, MaxAttempts = 5, BackoffRate = 2, MaxDelaySeconds = 300, JitterStrategy = "FULL" },
        ]
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.error", Next = "MarkFailed" }]
        Next  = "Report"
      }

      MarkExpired = local.mark.expired
      MarkFailed  = local.mark.failed

      Report = {
        Type     = "Task"
        Resource = "arn:aws:states:::lambda:invoke"
        Parameters = {
          FunctionName = var.approvals_function_arn
          Payload      = { "proposal.$" = "$.proposal" }
        }
        ResultPath = null
        Retry      = [{ ErrorEquals = ["States.ALL"], IntervalSeconds = 5, MaxAttempts = 4, BackoffRate = 2 }]
        # The change already ended. A message that cannot be updated does not alter that.
        Catch = [{ ErrorEquals = ["States.ALL"], ResultPath = "$.unreported", Next = "Ended" }]
        Next  = "Ended"
      }

      # A change that was not written must not look like a success, or no alarm would sound.
      Ended = {
        Type    = "Choice"
        Choices = [{ Variable = "$.result.status", StringEquals = "failed", Next = "NotApplied" }]
        Default = "Done"
      }

      NotApplied = {
        Type  = "Fail"
        Error = "NotApplied"
        Cause = "The proposal has the reason"
      }

      Done = {
        Type       = "Succeed"
        OutputPath = "$.result"
      }

      NeverAsked = {
        Type  = "Fail"
        Error = "NeverAsked"
        Cause = "The proposal could not be posted for approval"
      }
    }
  }
}

module "logs" {
  source = "../logs"

  name           = "/aws/vendedlogs/states/${var.name}"
  kms_key_arn    = var.kms_key_arn
  retention_days = var.log_retention_days
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["states.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:states:${var.region}:${var.account_id}:stateMachine:${var.name}"]
    }
  }
}

data "aws_iam_policy_document" "this" {
  #checkov:skip=CKV_AWS_356:Log delivery and X-Ray do not support resource level permissions
  #checkov:skip=CKV_AWS_111:Same reason

  statement {
    sid       = "RunSteps"
    actions   = ["lambda:InvokeFunction"]
    resources = [var.approvals_function_arn, var.writer_function_arn]
  }

  statement {
    sid       = "MarkProposals"
    actions   = ["dynamodb:UpdateItem"]
    resources = [var.table.arn]
  }

  statement {
    sid       = "UseTableKey"
    actions   = ["kms:Decrypt"]
    resources = [var.kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["dynamodb.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid = "DeliverLogsAndTraces"
    actions = [
      "logs:CreateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:DescribeLogGroups",
      "logs:DescribeResourcePolicies",
      "logs:GetLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:UpdateLogDelivery",
      "xray:GetSamplingRules",
      "xray:GetSamplingTargets",
      "xray:PutTelemetryRecords",
      "xray:PutTraceSegments",
    ]
    resources = ["*"]
  }
}

resource "aws_iam_role" "this" {
  name                 = var.name
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "this" {
  name   = "steps"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.this.json
}

resource "aws_sfn_state_machine" "this" {
  #checkov:skip=CKV_AWS_285:Steps are logged. Execution data is left out because it carries CRM text

  name       = var.name
  role_arn   = aws_iam_role.this.arn
  definition = jsonencode(local.definition)

  # Which steps ran and how they ended, without the CRM text they carried.
  logging_configuration {
    level                  = "ALL"
    include_execution_data = false
    log_destination        = "${module.logs.arn}:*"
  }

  tracing_configuration {
    enabled = true
  }

  depends_on = [aws_iam_role_policy.this]
}

output "arn" {
  value = aws_sfn_state_machine.this.arn
}

output "definition" {
  description = "The workflow, for tests."
  value       = aws_sfn_state_machine.this.definition
}
