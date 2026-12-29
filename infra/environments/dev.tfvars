environment              = "dev"
region                   = "us-east-1"
log_retention_days       = 14
kms_deletion_window_days = 7
images_to_keep           = 3
mfa                      = "OPTIONAL"

clients = {
  desktop = {
    callback_urls = ["http://localhost:3334/oauth/callback"]
  }
}

# Turn them on to try them. They post in a real channel.
pipeline_summary = { enabled = false }
meeting_briefs   = { enabled = false }
