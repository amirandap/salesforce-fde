# Runs without AWS credentials: terraform test

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_cloudformation_stack" {
    defaults = { outputs = { AliasArn = "arn:aws:lex:us-east-1:111122223333:bot-alias/BOT0000001/ALIAS00001" } }
  }
  mock_resource "aws_cloudwatch_event_rule" {
    defaults = { arn = "arn:aws:events:us-east-1:111122223333:rule/phone-ended" }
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
  mock_resource "aws_lambda_alias" {
    defaults = { arn = "arn:aws:lambda:us-east-1:111122223333:function:jobs:live" }
  }
  mock_resource "aws_dynamodb_table" {
    defaults = {
      arn        = "arn:aws:dynamodb:us-east-1:111122223333:table/table"
      stream_arn = "arn:aws:dynamodb:us-east-1:111122223333:table/table/stream/1"
    }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::audit" }
  }
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:111122223333:alarms" }
  }
  mock_resource "aws_kinesis_firehose_delivery_stream" {
    defaults = { arn = "arn:aws:firehose:us-east-1:111122223333:deliverystream/runs" }
  }
  mock_resource "aws_sfn_state_machine" {
    defaults = { arn = "arn:aws:states:us-east-1:111122223333:stateMachine:approvals" }
  }
  mock_resource "aws_cognito_user_pool" {
    defaults = { id = "us-east-1_abc", arn = "arn:aws:cognito-idp:us-east-1:111122223333:userpool/us-east-1_abc" }
  }
  mock_resource "aws_sqs_queue" {
    defaults = { arn = "arn:aws:sqs:us-east-1:111122223333:jobs.fifo" }
  }
  mock_resource "aws_scheduler_schedule_group" {
    defaults = { arn = "arn:aws:scheduler:us-east-1:111122223333:schedule-group/dev" }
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
    condition     = module.functions["mcp"].environment["MCP_RESOURCE_URL"] == output.mcp_url
    error_message = "The function and the API must agree on the address."
  }
  assert {
    condition     = module.functions["mcp"].environment["MCP_ALLOWED_CLIENTS"] == output.client_ids["desktop"]
    error_message = "The function must accept exactly the clients of this pool."
  }
  assert {
    condition = toset(module.api.public_routes) == toset([
      "GET /.well-known/oauth-protected-resource/mcp",
      "GET /settings",
      "GET /settings/{file}",
      "POST /slack/actions",
      "POST /slack/events",
    ])
    error_message = "A route became public: ${join(", ", module.api.public_routes)}"
  }
}

run "credentials_stay_out_of_the_function" {
  assert {
    condition = alltrue(flatten([
      for function in module.functions : [
        for name in keys(function.environment) : !contains(["SF_CLIENT_SECRET", "SLACK_TOKEN", "SLACK_SIGNING_SECRET"], name)
      ]
    ]))
    error_message = "The function gets the name of the secret, never its value."
  }
}

run "prod_cannot_drop_logs_early" {
  command = plan
  variables {
    audit_lock         = { days = 365 }
    environment        = "prod"
    log_retention_days = 30
  }
  expect_failures = [var.log_retention_days]
}

run "prod_requires_a_second_factor" {
  command = plan
  variables {
    audit_lock         = { days = 365 }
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

run "every_message_carries_its_scheduled_time" {
  assert {
    condition     = alltrue([for text in values(module.schedules.messages) : strcontains(text, "\"<aws.scheduler.scheduled-time>\"")])
    error_message = "The scheduler only fills in the time when the brackets arrive as they are."
  }
  assert {
    condition     = jsondecode(module.schedules.messages["find-meetings"]).every_minutes == 15
    error_message = "Numbers must reach the job as numbers."
  }
}

run "reserves_room_for_the_queue" {
  command = plan
  variables {
    jobs_function = { reserved_concurrency = 1 }
  }
  expect_failures = [var.jobs_function]
}

run "only_the_writer_can_write_to_salesforce" {
  assert {
    condition     = [for name, function in local.functions : name if contains(function.secrets, "salesforce-write")] == ["writer"]
    error_message = "The credential with write access belongs to the writer alone."
  }
  assert {
    condition     = alltrue([for function in ["decision", "questions"] : local.functions[function].secrets == ["slack-signing"]])
    error_message = "The functions that Slack calls must hold no other credential."
  }
}

run "audit_entries_are_locked_in_prod" {
  command = plan
  variables {
    environment        = "prod"
    log_retention_days = 365
    audit_lock         = { mode = "COMPLIANCE", days = 30 }
  }
  expect_failures = [var.audit_lock]
}

run "the_workflow_does_not_share_a_name_with_a_function" {
  assert {
    condition     = !contains([for name in keys(local.functions) : "${local.name}-${name}"], local.workflow_name)
    error_message = "Both create a role with their name, so the apply would stop halfway."
  }
}

run "a_role_can_only_call_the_chosen_model" {
  variables {
    model = { id = "global.anthropic.claude-opus-5-5", input_price = 4, output_price = 20 }
  }
  assert {
    condition     = [for name, function in local.functions : name if can(function.can.CallTheModel)] == ["jobs", "mcp"]
    error_message = "Only the server that offers call notes needs a model."
  }
  assert {
    condition     = local.model.profile_arn == "arn:aws:bedrock:us-east-1:111122223333:inference-profile/global.anthropic.claude-opus-5-5"
    error_message = "Unexpected profile: ${local.model.profile_arn}"
  }
  assert {
    condition     = local.model.foundation_arns[1] == "arn:aws:bedrock:::foundation-model/anthropic.claude-opus-5-5"
    error_message = "A global profile checks the model without a region or an account."
  }
  assert {
    condition     = keys(local.functions["mcp"].can.CallTheModelThroughItsProfile.only_if) == ["bedrock:InferenceProfileArn"]
    error_message = "The model must be reachable only through the profile."
  }
}

run "a_model_needs_a_profile_and_a_price" {
  command = plan
  variables {
    model = { id = "anthropic.claude-opus-5-5", input_price = 0 }
  }
  expect_failures = [var.model]
}

run "prod_never_moves_all_the_traffic_at_once" {
  command = plan
  variables {
    environment        = "prod"
    log_retention_days = 365
    audit_lock         = { days = 365 }
    release_traffic    = "CodeDeployDefault.LambdaAllAtOnce"
  }
  expect_failures = [var.release_traffic]
}

run "every_function_can_go_back" {
  assert {
    condition     = toset(keys(module.release.groups)) == toset(keys(local.functions))
    error_message = "A function without a deployment group would stay on its first version."
  }
}

run "the_evals_run_from_one_repository" {
  variables {
    github = { owner = "acme", owner_id = "1", repository = "crm", repository_id = "2" }
  }
  assert {
    condition     = module.evals.runner == "repo:acme@1/crm@2:environment:dev-check"
    error_message = "Unexpected subject: ${module.evals.runner}"
  }
}

run "every_function_leaves_its_runs_in_the_history" {
  assert {
    condition     = toset(module.runs.log_groups) == toset(keys(module.functions))
    error_message = "Without history: ${join(", ", setsubtract(keys(module.functions), module.runs.log_groups))}"
  }
}

run "nothing_keeps_the_text_of_the_model_unless_asked" {
  assert {
    condition     = length(module.model_log) == 0 && output.model_log == null
    error_message = "The log of the model is on by default."
  }
}

run "the_log_of_the_model_forgets" {
  variables {
    model_log = { auditors = ["arn:aws:iam::111122223333:role/security"] }
  }
  assert {
    condition     = module.model_log[0].days == 7
    error_message = "It keeps ${module.model_log[0].days} days."
  }
}

run "prod_never_keeps_the_text_of_the_model" {
  command = plan
  variables {
    environment        = "prod"
    log_retention_days = 365
    audit_lock         = { mode = "COMPLIANCE", days = 365 }
    model_log          = { auditors = ["arn:aws:iam::111122223333:role/security"] }
  }
  expect_failures = [var.model_log]
}

run "the_log_of_the_model_needs_a_reader" {
  command = plan
  variables {
    model_log = { auditors = [] }
  }
  expect_failures = [var.model_log]
}

run "a_budget_writes_to_someone" {
  command = plan
  variables {
    alarms = { monthly_budget = 50 }
  }
  expect_failures = [var.alarms]
}

run "a_budget_is_created_when_asked" {
  variables {
    alarms = { monthly_budget = 50, emails = ["ops@example.com"] }
  }
  assert {
    condition     = module.monitoring.budgets == ["50"]
    error_message = "There is no budget."
  }
}

run "no_email_is_received_unless_asked" {
  assert {
    condition     = length(module.mail_intake) + length(module.mail_queue) == 0 && output.mail_intake == null
    error_message = "The intake of email is on by default."
  }
  assert {
    condition = length(setintersection(
      toset(concat(keys(module.functions), keys(local.tables), keys(local.secrets), keys(module.schedules.messages))),
      toset(["mail", "mail-notice", "gmail", "gmail-watch", "gmail-pull"]),
    )) == 0
    error_message = "Something of the intake is left when it is off."
  }
}

# The mock only needs a file that exists.
run "ses_alone_opens_nothing_to_the_internet" {
  variables {
    mail_intake = {
      package = "tests/plan.tftest.hcl"
      ses     = { rule_set = "inbound", domains = ["in.acme.example"] }
    }
  }
  assert {
    condition     = contains(keys(module.functions), "mail") && !contains(keys(module.functions), "mail-notice")
    error_message = "Only Gmail needs the function for notices."
  }
  assert {
    condition     = !contains(module.api.public_routes, "POST /mail/notice") && output.mail_intake.notice_url == null
    error_message = "There is a public route that nothing uses."
  }
  assert {
    condition     = !contains(keys(local.secrets), "gmail") && toset(keys(local.functions["mail"].can)) == toset(["ReadSettings", "ReadMail", "RememberMail", "QueueJobs"])
    error_message = "It can do more than it needs: ${join(", ", keys(local.functions["mail"].can))}"
  }
  assert {
    condition     = module.mail_intake[0].rule == "salesforce-fde-dev-mail" && module.mail_intake[0].keep_days == 15
    error_message = "Unexpected rule or days."
  }
}

run "gmail_has_its_own_credential_and_a_signed_way_in" {
  variables {
    mail_intake = {
      package = "tests/plan.tftest.hcl"
      gmail   = { topic = "projects/acme/topics/mail", push_account = "push@acme.iam.gserviceaccount.com" }
    }
  }
  assert {
    condition     = contains(module.api.public_routes, "POST /mail/notice") && output.mail_intake.notice_url == local.functions["mail-notice"].environment.NOTICE_AUDIENCE
    error_message = "Google must sign for the same address that it calls."
  }
  assert {
    condition     = length(local.functions["mail-notice"].secrets) == 0 && join(",", local.functions["mail"].secrets) == "gmail"
    error_message = "The function open to the internet must hold no credential."
  }
  assert {
    condition     = module.mail_intake[0].rule == null && !contains(keys(local.functions["mail"].can), "ReadMail")
    error_message = "There is something of SES without SES."
  }
  assert {
    condition     = jsondecode(module.schedules.messages["gmail-watch"]).gmail == "watch"
    error_message = "Gmail would stop telling after a week."
  }
}

run "ses_never_takes_the_email_of_the_whole_account" {
  command = plan
  variables {
    mail_intake = { package = "tests/plan.tftest.hcl", ses = { rule_set = "inbound", domains = [] } }
  }
  expect_failures = [var.mail_intake]
}

run "what_failed_still_has_its_email" {
  command = plan
  variables {
    mail_intake = { package = "tests/plan.tftest.hcl", keep_days = 7, ses = { rule_set = "inbound", domains = ["in.acme.example"] } }
  }
  expect_failures = [var.mail_intake]
}

run "the_intake_needs_its_package" {
  command = plan
  variables {
    mail_intake = { package = "not-there.zip", ses = { rule_set = "inbound", domains = ["in.acme.example"] } }
  }
  expect_failures = [var.mail_intake]
}

run "stripe_is_off_unless_asked" {
  assert {
    condition     = !contains(keys(local.secrets), "stripe") && !contains(keys(module.schedules.messages), "billing-check")
    error_message = "Something of Stripe is left when it is off."
  }
}

run "only_the_jobs_read_stripe" {
  variables {
    stripe = true
  }
  assert {
    condition     = [for name, function in local.functions : name if contains(function.secrets, "stripe")] == ["jobs"]
    error_message = "The key of Stripe belongs to the jobs alone."
  }
  assert {
    condition     = jsondecode(module.schedules.messages["billing-check"]).job == "billing_check"
    error_message = "Nobody would compare anything."
  }
}

run "nobody_answers_the_phone_unless_asked" {
  assert {
    condition     = length(module.phone) == 0 && !contains(keys(local.functions), "phone") && !contains(keys(local.tables), "calls")
    error_message = "Without a phone there should be no flow, function or table for it."
  }
}

run "the_one_that_talks_cannot_write" {
  variables {
    phone = {
      instance_id = "00000000-0000-0000-0000-000000000001"
      queue_id    = "00000000-0000-0000-0000-000000000002"
    }
  }
  assert {
    condition     = local.functions["phone"].secrets == ["salesforce-read"] && !contains(keys(local.functions["phone"].can), "StartApprovals")
    error_message = "The function that talks to the caller only reads."
  }
  assert {
    condition     = local.functions["phone-writer"].secrets == ["salesforce-write"] && local.functions["phone-writer"].can["ReadCalls"].actions == ["dynamodb:GetItem"]
    error_message = "The function that writes reads what was confirmed, and cannot change it."
  }
  assert {
    condition     = alltrue([for next in flatten(values(module.phone[0].steps)) : contains(keys(module.phone[0].steps), next)])
    error_message = "A step of the flow goes to one that does not exist."
  }
  assert {
    condition     = alltrue([for name in keys(module.phone[0].steps) : name == "voice" || contains(flatten(values(module.phone[0].steps)), name)])
    error_message = "A step of the flow is never reached."
  }
}

run "a_speech_model_needs_a_generative_voice" {
  command = plan
  variables {
    phone = {
      instance_id      = "00000000-0000-0000-0000-000000000001"
      queue_id         = "00000000-0000-0000-0000-000000000002"
      speech_model_arn = "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-2-sonic-v1:0"
    }
  }
  expect_failures = [var.phone]
}

run "only_the_jobs_keep_prospects" {
  assert {
    condition     = [for name, function in local.functions : name if contains(keys(function.environment), "PROSPECTS_TABLE")] == ["jobs"]
    error_message = "What was read about a company is kept by the jobs and nobody else."
  }
}
