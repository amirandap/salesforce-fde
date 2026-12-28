# Checks the committed values of one environment:
# terraform test -test-directory=tests/environments -var-file=environments/prod.tfvars

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

variables {
  aws_account_id = "111122223333"
}

run "values_are_accepted" {
  command = plan
  assert {
    condition     = length(module.logs) == 3
    error_message = "Every function needs its own log group."
  }
}
