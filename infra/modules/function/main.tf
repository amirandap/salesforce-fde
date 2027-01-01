module "logs" {
  source = "../logs"

  name           = "/aws/lambda/${var.name}"
  kms_key_arn    = var.kms_key_arn
  retention_days = var.log_retention_days
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [var.account_id]
    }
  }
}

data "aws_iam_policy_document" "this" {
  #checkov:skip=CKV_AWS_356:X-Ray does not support resource level permissions
  #checkov:skip=CKV_AWS_111:Same reason

  source_policy_documents = compact([var.extra_policy])

  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${module.logs.arn}:*"]
  }

  statement {
    sid       = "SendTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }

  dynamic "statement" {
    for_each = length(var.secret_arns) > 0 ? [1] : []
    content {
      sid       = "ReadOwnSecrets"
      actions   = ["secretsmanager:GetSecretValue"]
      resources = var.secret_arns
    }
  }

  # The key only opens these secrets, and only when Secrets Manager asks.
  dynamic "statement" {
    for_each = length(var.secret_arns) > 0 ? [1] : []
    content {
      sid       = "DecryptOwnSecrets"
      actions   = ["kms:Decrypt"]
      resources = [var.kms_key_arn]
      condition {
        test     = "StringEquals"
        variable = "kms:ViaService"
        values   = ["secretsmanager.${var.region}.amazonaws.com"]
      }
      condition {
        test     = "StringEquals"
        variable = "kms:EncryptionContext:SecretARN"
        values   = var.secret_arns
      }
    }
  }
}

data "aws_iam_policy_document" "queue" {
  count = var.queue == null ? 0 : 1

  statement {
    sid       = "TakeMessages"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [var.queue.arn]
  }

  statement {
    sid       = "ReadMessages"
    actions   = ["kms:Decrypt"]
    resources = [var.kms_key_arn]
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["sqs.${var.region}.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy" "queue" {
  count = var.queue == null ? 0 : 1

  name   = "queue"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.queue[0].json
}

resource "aws_iam_role" "this" {
  name                 = var.name
  assume_role_policy   = data.aws_iam_policy_document.assume.json
  permissions_boundary = var.permissions_boundary
}

resource "aws_iam_role_policy" "this" {
  name   = "function"
  role   = aws_iam_role.this.id
  policy = data.aws_iam_policy_document.this.json
}

resource "aws_lambda_function" "this" {
  #checkov:skip=CKV_AWS_115:Concurrency is a parameter, new accounts have no room to reserve any
  #checkov:skip=CKV_AWS_116:Dead letter queues belong to the queue that calls the function
  #checkov:skip=CKV_AWS_117:It only talks to public APIs over TLS, a VPC would add a NAT and no protection
  #checkov:skip=CKV_AWS_272:It does not apply to container images, and the only zip comes from who deploys

  function_name = var.name
  role          = aws_iam_role.this.arn
  package_type  = var.package == null ? "Image" : "Zip"
  image_uri     = var.package == null ? var.image_uri : null
  filename      = var.package
  handler       = var.package == null ? null : var.handler
  runtime       = var.package == null ? null : "nodejs22.x"
  architectures = ["x86_64"]
  publish       = true

  source_code_hash = var.package == null ? null : filebase64sha256(var.package)

  memory_size                    = var.settings.memory_mb
  timeout                        = var.settings.timeout_seconds
  reserved_concurrent_executions = var.settings.reserved_concurrency
  kms_key_arn                    = var.kms_key_arn

  dynamic "image_config" {
    for_each = var.package == null ? [1] : []
    content {
      entry_point = ["python", "-m", "awslambdaric"]
      command     = [var.handler]
    }
  }

  environment {
    variables = var.environment
  }

  tracing_config {
    mode = "Active"
  }

  logging_config {
    log_format = "JSON"
    log_group  = module.logs.name
  }

  depends_on = [aws_iam_role_policy.this]
}

# Callers use the alias, so a release can move it without touching them.
resource "aws_lambda_alias" "live" {
  name             = "live"
  function_name    = aws_lambda_function.this.function_name
  function_version = aws_lambda_function.this.version

  # Only the first version goes live from here. After that CodeDeploy moves the traffic.
  lifecycle {
    ignore_changes = [function_version, routing_config]
  }
}

resource "aws_lambda_event_source_mapping" "queue" {
  count = var.queue == null ? 0 : 1

  function_name    = aws_lambda_alias.live.arn
  event_source_arn = var.queue.arn
  batch_size       = 1

  scaling_config {
    maximum_concurrency = var.queue.max_concurrency
  }

  depends_on = [aws_iam_role_policy.queue]
}

# Keeps trying until the change is stored. Skipping one would leave a hole in the archive.
resource "aws_lambda_event_source_mapping" "stream" {
  count = var.stream == null ? 0 : 1

  function_name     = aws_lambda_alias.live.arn
  event_source_arn  = var.stream.arn
  starting_position = "TRIM_HORIZON"
  batch_size        = 10

  depends_on = [aws_iam_role_policy.this]
}
