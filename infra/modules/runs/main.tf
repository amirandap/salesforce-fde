# Every run of every operation, kept for months next to the evals and queried the same way. The
# log groups forget sooner. Runs carry no CRM text, telemetry.py takes care of that.

variable "name" { type = string }
variable "account_id" { type = string }
variable "region" { type = string }
variable "kms_key_arn" { type = string }
variable "permissions_boundary" { type = string }

variable "history" {
  description = "Bucket, Glue database and Athena workgroup of the evals."
  type = object({
    bucket    = string
    database  = string
    workgroup = string
  })
}

variable "log_groups" {
  description = "Log group of each function, by short name."
  type        = map(string)
}

locals {
  bucket_arn = "arn:aws:s3:::${var.history.bucket}"
  stream     = "${var.name}-runs"
  stream_arn = "arn:aws:firehose:${var.region}:${var.account_id}:deliverystream/${local.stream}"

  columns = {
    operation        = "string"
    run_id           = "string"
    parent_run_id    = "string"
    trace_id         = "string"
    outcome          = "string"
    error            = "string"
    prompt           = "string"
    model            = "string"
    duration_ms      = "double"
    salesforce_calls = "bigint"
    salesforce_ms    = "double"
    input_tokens     = "bigint"
    output_tokens    = "bigint"
    cost_usd         = "double"
    approved         = "bigint"
    rejected         = "bigint"
  }
}

data "aws_iam_policy_document" "assume" {
  for_each = {
    firehose = { variable = "aws:SourceAccount", value = var.account_id }
    logs     = { variable = "aws:SourceArn", value = "arn:aws:logs:${var.region}:${var.account_id}:*" }
  }

  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["${each.key}.amazonaws.com"]
    }
    condition {
      test     = "StringLike"
      variable = each.value.variable
      values   = [each.value.value]
    }
  }
}

data "aws_iam_policy_document" "deliver" {
  statement {
    sid       = "AddRuns"
    actions   = ["s3:AbortMultipartUpload", "s3:PutObject"]
    resources = ["${local.bucket_arn}/runs/*", "${local.bucket_arn}/runs-failed/*"]
  }

  statement {
    sid       = "FindTheBucket"
    actions   = ["s3:GetBucketLocation", "s3:ListBucket", "s3:ListBucketMultipartUploads"]
    resources = [local.bucket_arn]
  }

  statement {
    sid       = "UseKeyThroughS3"
    actions   = ["kms:Decrypt", "kms:GenerateDataKey"]
    resources = [var.kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com"]
    }
  }
}

data "aws_iam_policy_document" "send" {
  statement {
    sid       = "SendRuns"
    actions   = ["firehose:PutRecord", "firehose:PutRecordBatch"]
    resources = [local.stream_arn]
  }
}

resource "aws_iam_role" "this" {
  for_each = { firehose = "runs-deliver", logs = "runs-send" }

  name                 = "${var.name}-${each.value}"
  assume_role_policy   = data.aws_iam_policy_document.assume[each.key].json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "this" {
  for_each = {
    firehose = data.aws_iam_policy_document.deliver.json
    logs     = data.aws_iam_policy_document.send.json
  }

  name   = "runs"
  role   = aws_iam_role.this[each.key].id
  policy = each.value
}

resource "aws_kinesis_firehose_delivery_stream" "this" {
  #checkov:skip=CKV_AWS_241:Runs carry no CRM text, and the bucket they end in uses the customer key
  name        = local.stream
  destination = "extended_s3"

  server_side_encryption {
    enabled  = true
    key_type = "AWS_OWNED_CMK"
  }

  extended_s3_configuration {
    role_arn            = aws_iam_role.this["firehose"].arn
    bucket_arn          = local.bucket_arn
    kms_key_arn         = var.kms_key_arn
    prefix              = "runs/day=!{timestamp:yyyy-MM-dd}/"
    error_output_prefix = "runs-failed/!{firehose:error-output-type}/"
    compression_format  = "GZIP"
    buffering_size      = 64
    buffering_interval  = 900

    # CloudWatch sends many lines packed in one record. This leaves one line of JSON per run.
    processing_configuration {
      enabled = true
      processors {
        type = "Decompression"
        parameters {
          parameter_name  = "CompressionFormat"
          parameter_value = "GZIP"
        }
      }
      processors {
        type = "CloudWatchLogProcessing"
        parameters {
          parameter_name  = "DataMessageExtraction"
          parameter_value = "true"
        }
      }
      processors {
        type = "AppendDelimiterToRecord"
        parameters {
          parameter_name  = "Delimiter"
          parameter_value = "\\n"
        }
      }
    }
  }

  depends_on = [aws_iam_role_policy.this]
}

resource "aws_cloudwatch_log_subscription_filter" "this" {
  for_each = var.log_groups

  name            = "runs"
  log_group_name  = each.value
  filter_pattern  = "{ $.run_id = \"*\" }"
  destination_arn = aws_kinesis_firehose_delivery_stream.this.arn
  role_arn        = aws_iam_role.this["logs"].arn

  depends_on = [aws_iam_role_policy.this]
}

resource "aws_glue_catalog_table" "runs" {
  name          = "runs"
  database_name = var.history.database
  table_type    = "EXTERNAL_TABLE"

  parameters = {
    EXTERNAL                       = "TRUE"
    "projection.enabled"           = "true"
    "projection.day.type"          = "date"
    "projection.day.format"        = "yyyy-MM-dd"
    "projection.day.range"         = "2026-12-01,NOW"
    "projection.day.interval"      = "1"
    "projection.day.interval.unit" = "DAYS"
    "storage.location.template"    = "s3://${var.history.bucket}/runs/day=$${day}/"
  }

  partition_keys {
    name = "day"
    type = "string"
  }

  storage_descriptor {
    location      = "s3://${var.history.bucket}/runs/"
    input_format  = "org.apache.hadoop.mapred.TextInputFormat"
    output_format = "org.apache.hadoop.hive.ql.io.HiveIgnoreKeyTextOutputFormat"

    ser_de_info {
      serialization_library = "org.openx.data.jsonserde.JsonSerDe"
    }

    dynamic "columns" {
      for_each = local.columns
      content {
        name = columns.key
        type = columns.value
      }
    }
  }
}

resource "aws_athena_named_query" "this" {
  for_each = {
    "What the model cost by month"     = <<-SQL
      SELECT substr(day, 1, 7) AS month, prompt, count(*) AS calls,
             round(sum(cost_usd), 2) AS dollars,
             round(100.0 * count_if(outcome = 'error') / count(*), 1) AS error_percent
      FROM runs
      WHERE operation LIKE 'model.%'
      GROUP BY substr(day, 1, 7), prompt
      ORDER BY month DESC, dollars DESC
    SQL
    "Approved as proposed, by version" = <<-SQL
      SELECT prompt, sum(approved) AS approved, sum(rejected) AS rejected,
             round(100.0 * sum(approved) / (sum(approved) + sum(rejected)), 1) AS approved_percent
      FROM runs
      WHERE operation = 'approval_decision' AND prompt IS NOT NULL
      GROUP BY prompt
      ORDER BY prompt DESC
    SQL
  }

  name      = each.key
  workgroup = var.history.workgroup
  database  = var.history.database
  query     = each.value
}

output "columns" {
  value = keys(local.columns)
}

output "log_groups" {
  value = keys(aws_cloudwatch_log_subscription_filter.this)
}
