variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "kms_key_arn" { type = string }

locals {
  here = "${var.region}:${var.account_id}"
}

# The most any role of this project can ever do, whatever its own policy says.
# A role gets what appears in both. Services join this list when a function needs them.
data "aws_iam_policy_document" "this" {
  #checkov:skip=CKV_AWS_356:X-Ray does not support resource level permissions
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
