# tests/test_engines.py runs this workflow for real, from a copy. Here the copy has to be equal.

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

run "the_workflow_that_was_tested_is_the_one_deployed" {
  command = plan
  module {
    source = "./modules/approval_flow"
  }
  variables {
    name                   = "approvals"
    account_id             = "123456789012"
    region                 = "us-east-1"
    kms_key_arn            = "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000000"
    permissions_boundary   = "arn:aws:iam::123456789012:policy/boundary"
    log_retention_days     = 14
    approvals_function_arn = "arn:aws:lambda:us-east-1:123456789012:function:approvals"
    writer_function_arn    = "arn:aws:lambda:us-east-1:123456789012:function:writer"
    table                  = { name = "proposals", arn = "arn:aws:dynamodb:us-east-1:123456789012:table/proposals" }
  }
  assert {
    condition     = output.definition == jsonencode(jsondecode(file("../tests/approval_flow.json")))
    error_message = "tests/approval_flow.json is not this workflow. Replace it with: ${output.definition}"
  }
}
