variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "permissions_boundary" { type = string }

variable "traffic" {
  description = "How a new version takes over, as a CodeDeploy configuration."
  type        = string
}

variable "functions" {
  description = "Name and alias of each function, by short name."
  type        = map(object({ name = string, alias = string }))
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["codedeploy.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

data "aws_iam_policy_document" "this" {
  #checkov:skip=CKV_AWS_356:Reading alarms does not support resource level permissions

  statement {
    sid       = "MoveTraffic"
    actions   = ["lambda:GetAlias", "lambda:GetProvisionedConcurrencyConfig", "lambda:UpdateAlias"]
    resources = flatten([for f in var.functions : [local.arns[f.name], "${local.arns[f.name]}:*"]])
  }

  statement {
    sid       = "WatchAlarms"
    actions   = ["cloudwatch:DescribeAlarms"]
    resources = ["*"]
  }
}

locals {
  arns = {
    for f in var.functions : f.name => "arn:aws:lambda:${var.region}:${var.account_id}:function:${f.name}"
  }
}

resource "aws_iam_role" "this" {
  name                 = "${var.name}-release"
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "this" {
  name   = "release"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.this.json
}

# Looks at the alias only and every minute, so it can stop a release while traffic is moving.
resource "aws_cloudwatch_metric_alarm" "failing" {
  for_each = var.functions

  alarm_name          = "${each.value.name}-release"
  alarm_description   = "${each.key} fails for its callers. A release in progress goes back"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  statistic           = "Sum"
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  period              = 60
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = each.value.name
    Resource     = "${each.value.name}:${each.value.alias}"
  }
}

resource "aws_codedeploy_app" "this" {
  name             = var.name
  compute_platform = "Lambda"
}

resource "aws_codedeploy_deployment_group" "this" {
  for_each = var.functions

  app_name               = aws_codedeploy_app.this.name
  deployment_group_name  = each.value.name
  deployment_config_name = var.traffic
  service_role_arn       = aws_iam_role.this.arn

  deployment_style {
    deployment_type   = "BLUE_GREEN"
    deployment_option = "WITH_TRAFFIC_CONTROL"
  }

  alarm_configuration {
    enabled = true
    alarms  = [aws_cloudwatch_metric_alarm.failing[each.key].alarm_name]
  }

  auto_rollback_configuration {
    enabled = true
    events  = ["DEPLOYMENT_FAILURE", "DEPLOYMENT_STOP_ON_ALARM"]
  }

  depends_on = [aws_iam_role_policy.this]
}

output "application" {
  value = aws_codedeploy_app.this.name
}

output "groups" {
  value = { for name, group in aws_codedeploy_deployment_group.this : name => group.deployment_group_name }
}
