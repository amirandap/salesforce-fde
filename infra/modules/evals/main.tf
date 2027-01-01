# History of the evals: a bucket the release writes to, a table over it and a place to query.

variable "name" { type = string }
variable "account_id" { type = string }
variable "region" { type = string }
variable "kms_key_arn" { type = string }
variable "permissions_boundary" { type = string }

variable "scan_limit_gb" {
  description = "Athena stops a query that would read more than this."
  type        = number
}

variable "runs_days" {
  description = "Days that the history of runs, which shares this bucket, is kept."
  type        = number
}

variable "runner" {
  description = "GitHub job that runs the evals, as the subject of its token. Null leaves it out."
  type        = string
}

variable "model" {
  type = object({
    profile_arn     = string
    foundation_arns = list(string)
  })
}

locals {
  bucket = "${var.name}-evals-${var.account_id}"

  columns = {
    commit_id     = "string"
    ran_at        = "string"
    suite         = "string"
    case_id       = "string"
    passed        = "boolean"
    expected      = "string"
    returned      = "string"
    error         = "string"
    duration_ms   = "double"
    model         = "string"
    prompt        = "string"
    input_tokens  = "bigint"
    output_tokens = "bigint"
    cost_usd      = "double"
  }
}

resource "aws_s3_bucket" "this" {
  #checkov:skip=CKV_AWS_18:Holds results over sample records, nothing private to watch
  #checkov:skip=CKV_AWS_144:A run can be repeated, a second region is not worth it
  #checkov:skip=CKV2_AWS_62:Nobody waits for these objects
  bucket = local.bucket
}

resource "aws_s3_bucket_versioning" "this" {
  bucket = aws_s3_bucket.this.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "this" {
  bucket = aws_s3_bucket.this.id
  rule {
    bucket_key_enabled = true
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = var.kms_key_arn
    }
  }
}

resource "aws_s3_bucket_public_access_block" "this" {
  bucket                  = aws_s3_bucket.this.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_lifecycle_configuration" "this" {
  bucket     = aws_s3_bucket.this.id
  depends_on = [aws_s3_bucket_versioning.this]

  rule {
    id     = "forget-query-answers"
    status = "Enabled"
    filter {
      prefix = "queries/"
    }
    expiration {
      days = 7
    }
  }

  dynamic "rule" {
    for_each = ["runs/", "runs-failed/"]
    content {
      id     = "forget-${trimsuffix(rule.value, "/")}"
      status = "Enabled"
      filter {
        prefix = rule.value
      }
      expiration {
        days = var.runs_days
      }
    }
  }

  rule {
    id     = "forget-old-versions"
    status = "Enabled"
    filter {}
    noncurrent_version_expiration {
      noncurrent_days = 30
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

data "aws_iam_policy_document" "tls_only" {
  statement {
    sid       = "OnlyOverTls"
    effect    = "Deny"
    actions   = ["s3:*"]
    resources = [aws_s3_bucket.this.arn, "${aws_s3_bucket.this.arn}/*"]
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

resource "aws_s3_bucket_policy" "this" {
  bucket     = aws_s3_bucket.this.id
  policy     = data.aws_iam_policy_document.tls_only.json
  depends_on = [aws_s3_bucket_public_access_block.this]
}

resource "aws_glue_catalog_database" "this" {
  name = replace("${var.name}-evals", "-", "_")
}

# Athena works out the days from the calendar, so no crawler has to find new folders.
resource "aws_glue_catalog_table" "results" {
  name          = "results"
  database_name = aws_glue_catalog_database.this.name
  table_type    = "EXTERNAL_TABLE"

  parameters = {
    EXTERNAL                       = "TRUE"
    "projection.enabled"           = "true"
    "projection.day.type"          = "date"
    "projection.day.format"        = "yyyy-MM-dd"
    "projection.day.range"         = "2026-12-01,NOW"
    "projection.day.interval"      = "1"
    "projection.day.interval.unit" = "DAYS"
    "storage.location.template"    = "s3://${aws_s3_bucket.this.bucket}/results/day=$${day}/"
  }

  partition_keys {
    name = "day"
    type = "string"
  }

  storage_descriptor {
    location      = "s3://${aws_s3_bucket.this.bucket}/results/"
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

resource "aws_athena_workgroup" "this" {
  name          = "${var.name}-evals"
  force_destroy = true

  configuration {
    enforce_workgroup_configuration    = true
    publish_cloudwatch_metrics_enabled = true
    bytes_scanned_cutoff_per_query     = var.scan_limit_gb * 1073741824

    result_configuration {
      output_location = "s3://${aws_s3_bucket.this.bucket}/queries/"
      encryption_configuration {
        encryption_option = "SSE_KMS"
        kms_key_arn       = var.kms_key_arn
      }
    }
  }
}

resource "aws_athena_named_query" "this" {
  for_each = {
    "Prompt versions compared" = <<-SQL
      SELECT suite, prompt, model, count(*) AS runs,
             round(100.0 * count_if(passed) / count(*), 1) AS passed_percent,
             round(avg(cost_usd), 5) AS cost_per_case,
             round(approx_percentile(duration_ms, 0.95)) AS p95_ms
      FROM results
      WHERE prompt IS NOT NULL
      GROUP BY suite, prompt, model
      ORDER BY suite, prompt DESC
    SQL
    "Cases that fail most"     = <<-SQL
      SELECT suite, case_id, count_if(NOT passed) AS failed, count(*) AS runs, max(day) AS last_run
      FROM results
      WHERE day >= date_format(current_date - INTERVAL '30' DAY, '%Y-%m-%d')
      GROUP BY suite, case_id
      HAVING count_if(NOT passed) > 0
      ORDER BY failed DESC
    SQL
  }

  name      = each.key
  workgroup = aws_athena_workgroup.this.id
  database  = aws_glue_catalog_database.this.name
  query     = each.value
}

# The role of the release job that runs the cases with the real model. It can call that model and
# add results, nothing else.

data "aws_iam_policy_document" "assume" {
  count = var.runner == null ? 0 : 1

  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = ["arn:aws:iam::${var.account_id}:oidc-provider/token.actions.githubusercontent.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = [var.runner]
    }
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:ref"
      values   = ["refs/heads/main"]
    }
  }
}

data "aws_iam_policy_document" "runner" {
  statement {
    sid       = "CallTheModel"
    actions   = ["bedrock:InvokeModel"]
    resources = [var.model.profile_arn]
  }

  statement {
    sid       = "CallTheModelThroughItsProfile"
    actions   = ["bedrock:InvokeModel"]
    resources = var.model.foundation_arns
    condition {
      test     = "StringEquals"
      variable = "bedrock:InferenceProfileArn"
      values   = [var.model.profile_arn]
    }
  }

  statement {
    sid       = "KeepResults"
    actions   = ["s3:GetObject", "s3:PutObject"]
    resources = ["${aws_s3_bucket.this.arn}/results/*", "${aws_s3_bucket.this.arn}/baseline.json"]
  }

  # Without it S3 answers "denied" instead of "not found" when there is no baseline yet.
  statement {
    sid       = "KnowWhatIsMissing"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.this.arn]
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

resource "aws_iam_role" "runner" {
  count = var.runner == null ? 0 : 1

  name                 = "${var.name}-evals"
  assume_role_policy   = data.aws_iam_policy_document.assume[0].json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "runner" {
  count = var.runner == null ? 0 : 1

  name   = "evals"
  role   = aws_iam_role.runner[0].id
  policy = data.aws_iam_policy_document.runner.json
}

output "bucket" {
  value = aws_s3_bucket.this.bucket
}

output "database" {
  value = aws_glue_catalog_database.this.name
}

output "workgroup" {
  value = aws_athena_workgroup.this.name
}

output "columns" {
  value = keys(local.columns)
}

output "runner" {
  value = var.runner
}
