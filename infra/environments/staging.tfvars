environment              = "staging"
region                   = "us-east-1"
log_retention_days       = 30
kms_deletion_window_days = 7
images_to_keep           = 5

clients = {
  desktop = {
    callback_urls = ["http://localhost:3334/oauth/callback"]
  }
}
