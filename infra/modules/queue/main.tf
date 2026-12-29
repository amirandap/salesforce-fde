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

# FIFO because the scheduler can deliver twice. Two equal messages within five minutes count once.
resource "aws_sqs_queue" "this" {
  name                        = "${var.name}.fifo"
  fifo_queue                  = true
  content_based_deduplication = true
  deduplication_scope         = "messageGroup"
  fifo_throughput_limit       = "perMessageGroupId"
  kms_master_key_id           = var.kms_key_arn
  visibility_timeout_seconds  = var.visibility_timeout_seconds
  message_retention_seconds   = 86400

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.failed.arn
    maxReceiveCount     = var.max_attempts
  })
}

# Messages that failed every try wait here for a person.
resource "aws_sqs_queue" "failed" {
  name                      = "${var.name}-failed.fifo"
  fifo_queue                = true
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
