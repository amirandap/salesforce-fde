# Where each email is left as it came, and the rule of SES that leaves it there. What to do with it
# is in the settings page. Gmail uses only the bucket.

variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "kms_key_arn" { type = string }

variable "keep_days" {
  description = "Days that an email is kept."
  type        = number
}

variable "queue" {
  description = "Queue that hears about each email, and the one for what could not be delivered."
  type        = object({ arn = string, failed_arn = string })
}

variable "ses" {
  description = "Active rule set of SES in the region, and the domains that receive there. Null without SES."
  type        = object({ rule_set = string, domains = set(string) })
}

locals {
  rule     = "${var.name}-mail"
  rule_arn = var.ses == null ? "" : "arn:aws:ses:${var.region}:${var.account_id}:receipt-rule-set/${var.ses.rule_set}:receipt-rule/${local.rule}"
}

resource "aws_s3_bucket" "this" {
  #checkov:skip=CKV_AWS_18:Forgets in days, and CloudTrail data events can record reads
  #checkov:skip=CKV_AWS_144:A second copy of the emails of customers is the opposite of what this wants
  #checkov:skip=CKV_AWS_21:Same reason, a version would outlive the limit
  #checkov:skip=CKV2_AWS_62:SES tells about each email by itself
  bucket = "${var.name}-mail-${var.account_id}"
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
  bucket = aws_s3_bucket.this.id
  rule {
    id     = "forget"
    status = "Enabled"
    filter {}
    expiration {
      days = var.keep_days
    }
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

data "aws_iam_policy_document" "bucket" {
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

  dynamic "statement" {
    for_each = var.ses == null ? [] : [1]
    content {
      sid       = "ReceiveMail"
      actions   = ["s3:PutObject"]
      resources = ["${aws_s3_bucket.this.arn}/inbox/*"]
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
        test     = "StringEquals"
        variable = "aws:SourceArn"
        values   = [local.rule_arn]
      }
    }
  }
}

resource "aws_s3_bucket_policy" "this" {
  bucket     = aws_s3_bucket.this.id
  policy     = data.aws_iam_policy_document.bucket.json
  depends_on = [aws_s3_bucket_public_access_block.this]
}

# SES says through a topic who each email was for. The file alone does not say it for a hidden copy.
resource "aws_sns_topic" "this" {
  count = var.ses == null ? 0 : 1

  name              = "${var.name}-mail"
  kms_master_key_id = var.kms_key_arn
}

data "aws_iam_policy_document" "topic" {
  count = var.ses == null ? 0 : 1

  statement {
    sid       = "OnlyThisRule"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.this[0].arn]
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
      test     = "StringEquals"
      variable = "aws:SourceArn"
      values   = [local.rule_arn]
    }
  }
}

resource "aws_sns_topic_policy" "this" {
  count = var.ses == null ? 0 : 1

  arn    = aws_sns_topic.this[0].arn
  policy = data.aws_iam_policy_document.topic[0].json
}

resource "aws_sns_topic_subscription" "queue" {
  count = var.ses == null ? 0 : 1

  topic_arn            = aws_sns_topic.this[0].arn
  protocol             = "sqs"
  endpoint             = var.queue.arn
  raw_message_delivery = true
  redrive_policy       = jsonencode({ deadLetterTargetArn = var.queue.failed_arn })
}

resource "aws_ses_receipt_rule" "this" {
  count = var.ses == null ? 0 : 1

  name          = local.rule
  rule_set_name = var.ses.rule_set
  recipients    = var.ses.domains
  enabled       = true
  scan_enabled  = true
  tls_policy    = "Require"

  s3_action {
    position          = 1
    bucket_name       = aws_s3_bucket.this.bucket
    object_key_prefix = "inbox/"
    topic_arn         = aws_sns_topic.this[0].arn
  }

  # Nothing may arrive before there is a place for it.
  depends_on = [
    aws_s3_bucket_policy.this,
    aws_s3_bucket_lifecycle_configuration.this,
    aws_s3_bucket_server_side_encryption_configuration.this,
    aws_sns_topic_policy.this,
    aws_sns_topic_subscription.queue,
  ]
}

output "bucket" {
  value = aws_s3_bucket.this.bucket
}

output "bucket_arn" {
  value = aws_s3_bucket.this.arn
}

output "keep_days" {
  value = var.keep_days
}

output "rule" {
  value = one(aws_ses_receipt_rule.this[*].name)
}
