# Runs without AWS credentials: terraform -chdir=infra/bootstrap test

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
  mock_resource "aws_iam_policy" {
    defaults = { arn = "arn:aws:iam::111122223333:policy/look" }
  }
  mock_resource "aws_kms_key" {
    defaults = { arn = "arn:aws:kms:us-east-1:111122223333:key/00000000-0000-0000-0000-000000000000" }
  }
}

variables {
  aws_account_id = "111122223333"
}

run "without_a_repository_github_gets_nothing" {
  assert {
    condition     = length(aws_iam_role.github) + length(aws_iam_openid_connect_provider.github) == 0
    error_message = "No repository was named, so nobody should get in."
  }
}

run "each_role_answers_to_one_job" {
  variables {
    github       = { owner = "acme", owner_id = "1", repository = "crm", repository_id = "2" }
    environments = ["dev", "prod"]
  }
  assert {
    condition     = toset(keys(output.github_roles)) == toset(["dev-check", "dev", "prod-check", "prod"])
    error_message = "Unexpected jobs: ${join(", ", keys(output.github_roles))}"
  }
  assert {
    condition     = local.subject == "repo:acme@1/crm@2:environment"
    error_message = "Unexpected subject: ${local.subject}"
  }
  assert {
    condition     = toset(keys(aws_iam_role_policy.change)) == toset(["dev", "prod"])
    error_message = "Only the roles that apply can change something."
  }
  # A release that could edit its own role would have every permission.
  assert {
    condition = alltrue(flatten([
      for role in aws_iam_role.github : [
        for environment in ["dev", "prod"] : !startswith(role.name, "salesforce-fde-${environment}-")
      ]
    ]))
    error_message = "A role of GitHub is within reach of an apply role."
  }
}

run "ids_are_numbers" {
  command = plan
  variables {
    github = { owner = "acme", owner_id = "acme", repository = "crm", repository_id = "2" }
  }
  expect_failures = [var.github]
}
