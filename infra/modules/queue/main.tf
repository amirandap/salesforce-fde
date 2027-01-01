variable "name" { type = string }
variable "kms_key_arn" { type = string }

variable "visibility_timeout_seconds" {
  description = "How long a message stays hidden while it is being worked on, and before a retry."
  type        = number
}

variable "max_attempts" {
  description = "Tries before a message is set aside."
  type        = number
}

variable "topic_arn" {
  description = "Topic that fills it. A topic cannot write to a queue that keeps the order, so it is a standard one."
  type        = string
  default     = null
}

variable "fifo" {
  description = "Keep the order of each group and drop repeated messages."
  type        = bool
  default     = true
}

variable "keep_seconds" {
  description = "How long a message waits for someone to take it."
  type        = number
  default     = 86400
}

locals {
  suffix = var.fifo ? ".fifo" : ""
}

# FIFO because the scheduler can deliver twice. Two equal messages within five minutes count once.
resource "aws_sqs_queue" "this" {
  name                        = "${var.name}${local.suffix}"
  fifo_queue                  = var.fifo
  content_based_deduplication = var.fifo
  deduplication_scope         = var.fifo ? "messageGroup" : null
  fifo_throughput_limit       = var.fifo ? "perMessageGroupId" : null
  kms_master_key_id           = var.kms_key_arn
  visibility_timeout_seconds  = var.visibility_timeout_seconds
  message_retention_seconds   = var.keep_seconds

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.failed.arn
    maxReceiveCount     = var.max_attempts
  })
}

# Messages that failed every try wait here for a person.
resource "aws_sqs_queue" "failed" {
  name                      = "${var.name}-failed${local.suffix}"
  fifo_queue                = var.fifo
  kms_master_key_id         = var.kms_key_arn
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue_redrive_allow_policy" "failed" {
  queue_url = aws_sqs_queue.failed.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.this.arn]
  })
}

data "aws_iam_policy_document" "tls_only" {
  for_each = { main = aws_sqs_queue.this.arn, failed = aws_sqs_queue.failed.arn }

  statement {
    sid       = "OnlyOverTls"
    effect    = "Deny"
    actions   = ["sqs:*"]
    resources = [each.value]
    principals {
      type        = "*"
      identifiers = ["*"]
    }
    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  dynamic "statement" {
    for_each = var.topic_arn == null ? [] : [1]
    content {
      sid       = "FromTheTopic"
      actions   = ["sqs:SendMessage"]
      resources = [each.value]
      principals {
        type        = "Service"
        identifiers = ["sns.amazonaws.com"]
      }
      condition {
        test     = "ArnEquals"
        variable = "aws:SourceArn"
        values   = [var.topic_arn]
      }
    }
  }
}

resource "aws_sqs_queue_policy" "this" {
  for_each = { main = aws_sqs_queue.this.id, failed = aws_sqs_queue.failed.id }

  queue_url = each.value
  policy    = data.aws_iam_policy_document.tls_only[each.key].json
}

output "arn" {
  value = aws_sqs_queue.this.arn
}

output "url" {
  value = aws_sqs_queue.this.url
}

output "failed_arn" {
  value = aws_sqs_queue.failed.arn
}

output "failed_name" {
  value = aws_sqs_queue.failed.name
}

output "name" {
  value = aws_sqs_queue.this.name
}
