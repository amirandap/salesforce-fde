variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "kms_key_arn" { type = string }
variable "permissions_boundary" { type = string }
variable "queue_arn" { type = string }

variable "schedules" {
  description = "What to put in the queue and when. The scheduled time is added to every message."
  type = map(object({
    enabled    = bool
    expression = string
    timezone   = optional(string, "UTC")
    message    = string           # JSON, a map would turn its numbers into text
    queue_arn  = optional(string) # another queue, without groups
  }))
}

resource "aws_scheduler_schedule_group" "this" {
  name = var.name
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_scheduler_schedule_group.this.arn]
    }
  }
}

data "aws_iam_policy_document" "send" {
  statement {
    sid       = "SendToQueue"
    actions   = ["sqs:SendMessage"]
    resources = distinct(concat([var.queue_arn], [for one in var.schedules : one.queue_arn if one.queue_arn != null]))
  }

  statement {
    sid       = "EncryptMessages"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [var.kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["sqs.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "this" {
  name                 = "${var.name}-scheduler"
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "this" {
  name   = "send"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.send.json
}

resource "aws_scheduler_schedule" "this" {
  for_each = var.schedules

  name                         = each.key
  group_name                   = aws_scheduler_schedule_group.this.name
  state                        = each.value.enabled ? "ENABLED" : "DISABLED"
  schedule_expression          = each.value.expression
  schedule_expression_timezone = each.value.timezone
  kms_key_arn                  = var.kms_key_arn

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = coalesce(each.value.queue_arn, var.queue_arn)
    role_arn = aws_iam_role.this.arn
    # jsonencode would write the angle brackets as \u003c and the time would never be filled in.
    input = replace(replace(
      jsonencode(merge(jsondecode(each.value.message), { scheduled_at = "<aws.scheduler.scheduled-time>" })),
    "\\u003c", "<"), "\\u003e", ">")

    dynamic "sqs_parameters" {
      for_each = each.value.queue_arn == null ? [1] : []
      content {
        message_group_id = each.key
      }
    }

    retry_policy {
      maximum_event_age_in_seconds = 900
      maximum_retry_attempts       = 10
    }
  }

  depends_on = [aws_iam_role_policy.this]
}

output "messages" {
  description = "What each schedule sends, for tests."
  value       = { for name, schedule in aws_scheduler_schedule.this : name => schedule.target[0].input }
}

output "states" {
  description = "Which schedules are on, for tests."
  value       = { for name, schedule in aws_scheduler_schedule.this : name => schedule.state }
}
