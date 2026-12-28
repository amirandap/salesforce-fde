# Runs without AWS credentials: terraform test

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:111122223333:key/00000000-0000-0000-0000-000000000000" }
  }
}

variables {
  aws_account_id     = "111122223333"
  environment        = "dev"
  log_retention_days = 14
}

run "names_carry_the_environment" {
  assert {
    condition     = output.log_groups["mcp"] == "/aws/lambda/salesforce-fde-dev-mcp"
    error_message = "Log group name is wrong: ${output.log_groups["mcp"]}"
  }
  assert {
    condition     = length(output.log_groups) == 3
    error_message = "Every function needs its own log group."
  }
}

run "prod_cannot_drop_logs_early" {
  command = plan
  variables {
    environment        = "prod"
    log_retention_days = 30
  }
  expect_failures = [var.log_retention_days]
}

run "rejects_unknown_environment" {
  command = plan
  variables { environment = "qa" }
  expect_failures = [var.environment]
}

run "rejects_a_malformed_account" {
  command = plan
  variables { aws_account_id = "1234" }
  expect_failures = [var.aws_account_id]
}

run "always_leaves_an_image_to_roll_back_to" {
  command = plan
  variables { images_to_keep = 1 }
  expect_failures = [var.images_to_keep]
}
