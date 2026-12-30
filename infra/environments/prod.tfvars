environment              = "prod"
region                   = "us-east-1"
log_retention_days       = 365
kms_deletion_window_days = 30
images_to_keep           = 20

mcp_function = {
  memory_mb            = 1536
  reserved_concurrency = 20
}

api_throttle = {
  burst           = 100
  rate_per_second = 50
}

clients = {
  desktop = {
    callback_urls = ["http://localhost:3334/oauth/callback"]
  }
}

jobs_function = {
  max_concurrency = 5
}

audit_lock = {
  mode = "COMPLIANCE"
  days = 365
}

release_traffic = "CodeDeployDefault.LambdaCanary10Percent10Minutes"
