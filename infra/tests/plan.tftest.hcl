# Runs without AWS credentials: terraform test

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:111122223333:key/00000000-0000-0000-0000-000000000000" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::111122223333:policy/boundary" }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::111122223333:role/function" }
  }
  mock_resource "aws_lambda_function" {
    defaults = { arn = "arn:aws:lambda:us-east-1:111122223333:function:mcp" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-1:111122223333:log-group:group" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-1:111122223333:secret:read-AbCdEf" }
  }
  mock_resource "aws_apigatewayv2_api" {
    defaults = {
      api_endpoint  = "https://abc123.execute-api.us-east-1.amazonaws.com"
      execution_arn = "arn:aws:execute-api:us-east-1:111122223333:abc123"
    }
  }
}

variables {
  aws_account_id     = "111122223333"
  environment        = "dev"
  log_retention_days = 14
  image_tag          = "abc1234"
  salesforce         = { domain = "https://acme.my.salesforce.com" }
  clients            = { desktop = { callback_urls = ["http://localhost:3334/oauth/callback"] } }
}

run "the_server_only_accepts_its_own_tokens" {
  assert {
    condition     = output.mcp_url == "https://abc123.execute-api.us-east-1.amazonaws.com/mcp"
    error_message = "Unexpected address: ${output.mcp_url}"
  }
  assert {
    condition     = module.mcp.environment["MCP_RESOURCE_URL"] == output.mcp_url
    error_message = "The function and the API must agree on the address."
  }
  assert {
    condition     = module.mcp.environment["MCP_ALLOWED_CLIENTS"] == output.client_ids["desktop"]
    error_message = "The function must accept exactly the clients of this pool."
  }
  assert {
    condition     = module.api.authorization["ANY /mcp"] == "JWT"
    error_message = "/mcp must require a token."
  }
  assert {
    condition     = [for route, kind in module.api.authorization : route if kind != "JWT"] == ["GET /.well-known/oauth-protected-resource/mcp"]
    error_message = "Only the sign-in metadata may be public."
  }
}

run "credentials_stay_out_of_the_function" {
  assert {
    condition     = length([for name in keys(module.mcp.environment) : name if strcontains(name, "CLIENT_SECRET")]) == 0
    error_message = "The function gets the name of the secret, never its value."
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

run "prod_requires_a_second_factor" {
  command = plan
  variables {
    environment        = "prod"
    log_retention_days = 365
    mfa                = "OPTIONAL"
  }
  expect_failures = [var.mfa]
}

run "rejects_unknown_environment" {
  command = plan
  variables {
    environment = "qa"
  }
  expect_failures = [var.environment]
}

run "rejects_a_malformed_account" {
  command = plan
  variables {
    aws_account_id = "1234"
  }
  expect_failures = [var.aws_account_id]
}

run "always_leaves_an_image_to_roll_back_to" {
  command = plan
  variables {
    images_to_keep = 1
  }
  expect_failures = [var.images_to_keep]
}

run "needs_a_fixed_image" {
  command = plan
  variables {
    image_tag = "latest"
  }
  expect_failures = [var.image_tag]
}

run "only_talks_to_salesforce" {
  command = plan
  variables {
    salesforce = { domain = "https://evil.example.com" }
  }
  expect_failures = [var.salesforce]
}

run "only_salesforce_at_the_end_too" {
  command = plan
  variables {
    salesforce = { domain = "https://acme.my.salesforce.com.evil.example" }
  }
  expect_failures = [var.salesforce]
}

run "answers_before_the_api_gives_up" {
  command = plan
  variables {
    mcp_function = { timeout_seconds = 60 }
  }
  expect_failures = [var.mcp_function]
}

run "zero_concurrency_is_off" {
  command = plan
  variables {
    mcp_function = { reserved_concurrency = 0 }
  }
  expect_failures = [var.mcp_function]
}

run "tokens_never_travel_in_clear" {
  command = plan
  variables {
    clients = { web = { callback_urls = ["http://crm.example.com/callback"] } }
  }
  expect_failures = [var.clients]
}

run "someone_must_be_able_to_sign_in" {
  command = plan
  variables {
    clients = {}
  }
  expect_failures = [var.clients]
}
