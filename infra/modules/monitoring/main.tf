variable "name" { type = string }
variable "region" { type = string }
variable "kms_key_arn" { type = string }
variable "metrics_namespace" { type = string }
variable "api_id" { type = string }
variable "state_machine_arn" { type = string }
variable "failed_jobs_queue" { type = string }
variable "archive_function" { type = string }

variable "mail" {
  description = "Queues of the intake of email, and its rule in SES. Null without intake."
  type        = object({ queue = string, failed_queue = string, rule = string })
  default     = null
}

variable "model_operations" {
  description = "Operations that call the model, one for each prompt."
  type        = set(string)
}

variable "monthly_budget" {
  description = "Dollars a month for the whole account. Null for no alert."
  type        = number
}

variable "emails" {
  description = "Who hears about an alarm. Each address has to accept the subscription."
  type        = set(string)
}

variable "functions" {
  description = "Function name and timeout, by short name."
  type = map(object({
    name            = string
    timeout_seconds = number
  }))
}

variable "limits" {
  type = object({
    errors          = number
    model_cost      = number
    rejected        = number
    slow_percent    = number
    archive_lag_min = number
  })
}

resource "aws_sns_topic" "alarms" {
  name              = "${var.name}-alarms"
  kms_master_key_id = var.kms_key_arn
}

resource "aws_sns_topic_subscription" "email" {
  for_each = var.emails

  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = each.value
}

locals {
  per_function = merge([
    for key, function in var.functions : {
      "${key}-errors" = {
        about      = "${key} failed. Its log group has the error"
        namespace  = "AWS/Lambda"
        metric     = "Errors"
        statistic  = "Sum"
        threshold  = var.limits.errors
        dimensions = { FunctionName = function.name }
      }
      "${key}-slow" = {
        about      = "${key} is close to its timeout"
        namespace  = "AWS/Lambda"
        metric     = "Duration"
        percentile = "p95"
        threshold  = function.timeout_seconds * 1000 * var.limits.slow_percent / 100
        dimensions = { FunctionName = function.name }
      }
    }
  ]...)

  per_model_operation = {
    for operation in var.model_operations : "model-errors-${replace(operation, "_", "-")}" => {
      about      = "Calls to the model for ${operation} fail or are cut off"
      namespace  = var.metrics_namespace
      metric     = "errors"
      statistic  = "Sum"
      threshold  = var.limits.errors
      dimensions = { operation = "model.${operation}" }
    }
  }

  alarms = merge(local.per_function, local.per_model_operation, {
    api-errors = {
      about      = "The API answered with server errors"
      namespace  = "AWS/ApiGateway"
      metric     = "5xx"
      statistic  = "Sum"
      threshold  = var.limits.errors
      dimensions = { ApiId = var.api_id }
    }
    jobs-given-up = {
      about      = "A job failed every try and waits in the failed queue"
      namespace  = "AWS/SQS"
      metric     = "ApproximateNumberOfMessagesVisible"
      statistic  = "Maximum"
      threshold  = 1
      dimensions = { QueueName = var.failed_jobs_queue }
    }
    approvals-broken = {
      about      = "A change was approved and not written, or nobody could be asked"
      namespace  = "AWS/States"
      metric     = "ExecutionsFailed"
      statistic  = "Sum"
      threshold  = 1
      dimensions = { StateMachineArn = var.state_machine_arn }
    }
    changes-not-applied = {
      about      = "Approved changes could not be written to Salesforce"
      namespace  = var.metrics_namespace
      metric     = "errors"
      statistic  = "Sum"
      threshold  = var.limits.errors
      dimensions = { operation = "change_apply" }
    }
    # The stream forgets after 24 hours, so this one cannot wait until tomorrow.
    audit-behind = {
      about      = "The audit archive is falling behind"
      namespace  = "AWS/Lambda"
      metric     = "IteratorAge"
      statistic  = "Maximum"
      threshold  = var.limits.archive_lag_min * 60000
      dimensions = { FunctionName = var.archive_function }
    }
  }, local.mail)

  mail = { for key, alarm in {
    mail-given-up = {
      about      = "An email could not be read and waits in the failed queue. If the emails are off in the settings page, that is why"
      namespace  = "AWS/SQS"
      metric     = "ApproximateNumberOfMessagesVisible"
      statistic  = "Maximum"
      threshold  = 1
      dimensions = { QueueName = try(var.mail.failed_queue, "") }
    }
    mail-waiting = {
      about      = "An email has waited for an hour and nobody has read it"
      namespace  = "AWS/SQS"
      metric     = "ApproximateAgeOfOldestMessage"
      statistic  = "Maximum"
      threshold  = 3600
      dimensions = { QueueName = try(var.mail.queue, "") }
    }
    mail-refused = {
      about      = "SES received an email and could not leave it in the bucket. It tries for 36 hours"
      namespace  = "AWS/SES"
      metric     = "PublishFailure"
      statistic  = "Sum"
      threshold  = 1
      dimensions = { RuleName = try(var.mail.rule, "") }
    }
  } : key => alarm if var.mail != null && (key != "mail-refused" || try(var.mail.rule, null) != null) }

  wide = { height = 6, width = 12, type = "metric" }
}

resource "aws_cloudwatch_metric_alarm" "this" {
  for_each = local.alarms

  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = each.value.about
  namespace           = each.value.namespace
  metric_name         = each.value.metric
  statistic           = try(each.value.statistic, null)
  extended_statistic  = try(each.value.percentile, null)
  threshold           = each.value.threshold
  dimensions          = each.value.dimensions
  comparison_operator = "GreaterThanOrEqualToThreshold"
  period              = try(each.value.period, 300)
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]
}

resource "aws_cloudwatch_metric_alarm" "model_cost" {
  alarm_name          = "${var.name}-model-cost"
  alarm_description   = "The model cost ${var.limits.model_cost} dollars or more in a day, all prompts together"
  threshold           = var.limits.model_cost
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  metric_query {
    id          = "total"
    label       = "Dollars"
    expression  = join("+", [for operation in var.model_operations : "FILL(${operation},0)"])
    return_data = true
  }

  dynamic "metric_query" {
    for_each = var.model_operations
    content {
      id = metric_query.value
      metric {
        namespace   = var.metrics_namespace
        metric_name = "cost_usd"
        dimensions  = { operation = "model.${metric_query.value}" }
        stat        = "Sum"
        period      = 86400
      }
    }
  }
}

# The alarm above sees only what this project spends on the model. This one sees the bill.
resource "aws_budgets_budget" "month" {
  count = var.monthly_budget == null ? 0 : 1

  name         = "${var.name}-month"
  budget_type  = "COST"
  time_unit    = "MONTHLY"
  limit_amount = tostring(var.monthly_budget)
  limit_unit   = "USD"

  dynamic "notification" {
    for_each = { ACTUAL = 80, FORECASTED = 100 }
    content {
      notification_type          = notification.key
      threshold                  = notification.value
      threshold_type             = "PERCENTAGE"
      comparison_operator        = "GREATER_THAN"
      subscriber_email_addresses = var.emails
    }
  }
}

# People saying no is the best sign that proposals got worse. Under five decisions says nothing.
resource "aws_cloudwatch_metric_alarm" "rejected" {
  alarm_name          = "${var.name}-proposals-rejected"
  alarm_description   = "People reject ${var.limits.rejected}% or more of the proposed changes"
  threshold           = var.limits.rejected
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alarms.arn]
  ok_actions          = [aws_sns_topic.alarms.arn]

  metric_query {
    id          = "share"
    label       = "Rejected"
    expression  = "IF(FILL(no,0)+FILL(yes,0)>=5, 100*FILL(no,0)/(FILL(no,0)+FILL(yes,0)), 0)"
    return_data = true
  }

  dynamic "metric_query" {
    for_each = { yes = "approved", no = "rejected" }
    content {
      id = metric_query.key
      metric {
        namespace   = var.metrics_namespace
        metric_name = metric_query.value
        dimensions  = { operation = "approval_decision" }
        stat        = "Sum"
        period      = 86400
      }
    }
  }
}

resource "aws_cloudwatch_dashboard" "this" {
  dashboard_name = var.name
  dashboard_body = jsonencode({
    widgets = concat(
      [merge(local.wide, {
        type   = "alarm"
        width  = 24
        height = 3
        properties = {
          title  = "Alarms"
          alarms = concat(values(aws_cloudwatch_metric_alarm.this)[*].arn, [aws_cloudwatch_metric_alarm.model_cost.arn, aws_cloudwatch_metric_alarm.rejected.arn])
        }
      })],
      [
        for title, metric in {
          "Runs by operation"      = ["duration_ms", "SampleCount"]
          "Errors by operation"    = ["errors", "Sum"]
          "Time by operation, p95" = ["duration_ms", "p95"]
          "Salesforce share, p95"  = ["salesforce_ms", "p95"]
          } : merge(local.wide, {
            properties = {
              title   = title
              region  = var.region
              period  = 300
              metrics = [[{ expression = "SEARCH('{${var.metrics_namespace},operation} MetricName=\"${metric[0]}\"', '${metric[1]}', 300)" }]]
            }
        })
      ],
      [
        for title, metric in {
          "Model cost per day, dollars"         = "cost_usd"
          "Rejected per day, by prompt version" = "rejected"
          "Approved per day, by prompt version" = "approved"
          "Tokens written per day"              = "output_tokens"
          } : merge(local.wide, {
            properties = {
              title   = title
              region  = var.region
              period  = 86400
              metrics = [[{ expression = "SEARCH('{${var.metrics_namespace},operation,prompt} MetricName=\"${metric}\"', 'Sum', 86400)" }]]
            }
        })
      ],
      [
        merge(local.wide, {
          properties = {
            title  = "Approvals"
            region = var.region
            stat   = "Sum"
            period = 3600
            metrics = [
              for metric in ["ExecutionsStarted", "ExecutionsSucceeded", "ExecutionsFailed"] :
              ["AWS/States", metric, "StateMachineArn", var.state_machine_arn]
            ]
          }
        }),
        merge(local.wide, {
          type = "text"
          properties = {
            markdown = join("\n", [
              "## Do the drafts help?",
              "The numbers of the weekly message in Slack. Each point is the week of cases that ended seven days before.",
              "",
              "- **Cases, closed, opened again:** from Salesforce. Opened again needs the field history of the case status.",
              "- **First answer:** the first email or public comment of the team. It counts all hours, not only working ones.",
              "- **Draft approved or rejected:** from the decisions in Slack.",
              "",
              "A case gets no draft when nothing answered before covers it, so the groups are not alike. A better number for one does not prove that the draft made it better.",
            ])
          }
        }),
        ], [
        for title, metric in {
          "Cases by group"                    = "cases"
          "Opened again by group"             = "reopened"
          "First answer by group, hours"      = "first_answer_hours"
          "Same contact back within 72 hours" = "came_back"
          } : merge(local.wide, {
            properties = {
              title   = title
              region  = var.region
              period  = 86400
              start   = "-P84D"
              end     = "P0D"
              metrics = [[{ expression = "SEARCH('{${var.metrics_namespace},report,group} report=\"support_results\" MetricName=\"${metric}\"', 'Maximum', 86400)" }]]
            }
        })
        ], [
        merge(local.wide, {
          type = "log"
          properties = {
            title  = "Latest errors"
            region = var.region
            view   = "table"
            query  = "${join(" | ", [for function in var.functions : "SOURCE '/aws/lambda/${function.name}'"])} | filter outcome = 'error' | fields @timestamp, operation, error, run_id, trace_id | sort @timestamp desc | limit 20"
          }
        }),
      ],
    )
  })
}

output "topic_arn" {
  value = aws_sns_topic.alarms.arn
}

output "alarm_names" {
  value = keys(aws_cloudwatch_metric_alarm.this)
}

output "model_operations" {
  value = var.model_operations
}

output "budgets" {
  value = aws_budgets_budget.month[*].limit_amount
}
