variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "deletion_window_days" { type = number }

variable "receives_mail" {
  description = "Whether SES leaves emails in a bucket and tells a topic, and the topic tells a queue."
  type        = bool
  default     = false
}

data "aws_iam_policy_document" "key" {
  #checkov:skip=CKV_AWS_109:A key policy has to let the account manage the key
  #checkov:skip=CKV_AWS_111:Same reason
  #checkov:skip=CKV_AWS_356:In a key policy the only possible resource is the key itself

  # Hands access control to IAM. Without it nobody could manage the key.
  statement {
    sid       = "AccountUsesIam"
    actions   = ["kms:*"]
    resources = ["*"]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${var.account_id}:root"]
    }
  }

  statement {
    sid = "CloudWatchLogsOfThisProject"
    actions = [
      "kms:Decrypt",
      "kms:DescribeKey",
      "kms:Encrypt",
      "kms:GenerateDataKey*",
      "kms:ReEncrypt*",
    ]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values = [
        "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/lambda/${var.name}-*",
        "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/apigateway/${var.name}",
        "arn:aws:logs:${var.region}:${var.account_id}:log-group:/aws/vendedlogs/states/${var.name}-*",
      ]
    }
  }

  # Only used when the log of the model is on.
  statement {
    sid       = "BedrockLogsOfThisAccount"
    actions   = ["kms:GenerateDataKey"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["bedrock.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:bedrock:${var.region}:${var.account_id}:*"]
    }
  }

  # Alarms publish to an encrypted topic.
  statement {
    sid       = "AlarmsOfThisAccount"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
    resources = ["*"]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }

  # For the bucket, AWS documents these two conditions. For a topic it documents none, so there the
  # context of the encryption says which one.
  dynamic "statement" {
    for_each = var.receives_mail ? [1] : []
    content {
      sid       = "MailOfThisAccount"
      actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
      resources = ["*"]
      principals {
        type        = "Service"
        identifiers = ["ses.amazonaws.com"]
      }
      condition {
        test     = "StringEquals"
        variable = "aws:SourceAccount"
        values   = [var.account_id]
      }
      condition {
        test     = "ArnLike"
        variable = "aws:SourceArn"
        values   = ["arn:aws:ses:${var.region}:${var.account_id}:receipt-rule-set/*:receipt-rule/${var.name}-mail"]
      }
    }
  }

  dynamic "statement" {
    for_each = var.receives_mail ? {
      ses = { variable = "kms:EncryptionContext:aws:sns:topicArn", values = ["arn:aws:sns:${var.region}:${var.account_id}:${var.name}-mail"] }
      sns = { variable = "kms:EncryptionContext:aws:sqs:arn", values = [for queue in ["mail", "mail-failed"] : "arn:aws:sqs:${var.region}:${var.account_id}:${var.name}-${queue}"] }
    } : {}
    content {
      sid       = "MailNoticesFrom${title(statement.key)}"
      actions   = ["kms:Decrypt", "kms:GenerateDataKey*"]
      resources = ["*"]
      principals {
        type        = "Service"
        identifiers = ["${statement.key}.amazonaws.com"]
      }
      condition {
        test     = "StringEquals"
        variable = statement.value.variable
        values   = statement.value.values
      }
    }
  }
}

resource "aws_kms_key" "this" {
  description             = "Data of ${var.name}"
  enable_key_rotation     = true
  deletion_window_in_days = var.deletion_window_days
  policy                  = data.aws_iam_policy_document.key.json
}

resource "aws_kms_alias" "this" {
  name          = "alias/${var.name}"
  target_key_id = aws_kms_key.this.key_id
}

output "key_arn" {
  value = aws_kms_key.this.arn
}
