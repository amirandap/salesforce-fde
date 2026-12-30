variable "name" { type = string }
variable "region" { type = string }
variable "kms_key_arn" { type = string }
variable "metrics_namespace" { type = string }
variable "api_id" { type = string }
variable "state_machine_arn" { type = string }
variable "failed_jobs_queue" { type = string }
variable "archive_function" { type = string }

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

  alarms = merge(local.per_function, {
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
    model-errors = {
      about      = "Calls to the model fail or are cut off"
      namespace  = var.metrics_namespace
      metric     = "errors"
      statistic  = "Sum"
      threshold  = var.limits.errors
      dimensions = { operation = "model.call_notes" }
    }
    model-cost = {
      about      = "The model cost more than ${var.limits.model_cost} dollars in a day"
      namespace  = var.metrics_namespace
      metric     = "cost_usd"
      statistic  = "Sum"
      threshold  = var.limits.model_cost
      period     = 86400
      dimensions = { operation = "model.call_notes" }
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
  })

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
          alarms = concat(values(aws_cloudwatch_metric_alarm.this)[*].arn, [aws_cloudwatch_metric_alarm.rejected.arn])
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
