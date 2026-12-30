variable "name" { type = string }
variable "region" { type = string }
variable "account_id" { type = string }
variable "deletion_protection" { type = bool }

variable "mfa" {
  type = string
}

variable "clients" {
  type = map(object({
    callback_urls        = set(string)
    scope                = string
    logout_urls          = optional(set(string), [])
    access_token_minutes = number
    refresh_token_days   = number
  }))
}

resource "aws_cognito_user_pool" "this" {
  name                = var.name
  deletion_protection = var.deletion_protection ? "ACTIVE" : "INACTIVE"
  mfa_configuration   = var.mfa
  username_attributes = ["email"]

  # Nobody can sign up. An administrator adds each person.
  admin_create_user_config {
    allow_admin_create_user_only = true
  }

  password_policy {
    minimum_length                   = 14
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 3
  }

  dynamic "software_token_mfa_configuration" {
    for_each = var.mfa == "OFF" ? [] : [1]
    content {
      enabled = true
    }
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }
}

# Hosts the sign-in page.
resource "aws_cognito_user_pool_domain" "this" {
  domain       = "${var.name}-${var.account_id}"
  user_pool_id = aws_cognito_user_pool.this.id
}

resource "aws_cognito_resource_server" "crm" {
  identifier   = "crm"
  name         = "Salesforce tools"
  user_pool_id = aws_cognito_user_pool.this.id

  scope {
    scope_name        = "read"
    scope_description = "Read the CRM and propose changes"
  }

  # Only the settings page asks for it, so an assistant's token cannot change settings.
  scope {
    scope_name        = "settings"
    scope_description = "Open the settings page"
  }
}

# Assistants run on people's machines and cannot keep a secret, so they use PKCE instead.
resource "aws_cognito_user_pool_client" "this" {
  for_each = var.clients

  name            = each.key
  user_pool_id    = aws_cognito_user_pool.this.id
  generate_secret = false

  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "${aws_cognito_resource_server.crm.identifier}/${each.value.scope}"]
  callback_urls                        = each.value.callback_urls
  logout_urls                          = each.value.logout_urls
  supported_identity_providers         = ["COGNITO"]

  access_token_validity  = each.value.access_token_minutes
  id_token_validity      = each.value.access_token_minutes
  refresh_token_validity = each.value.refresh_token_days
  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }

  enable_token_revocation       = true
  prevent_user_existence_errors = "ENABLED"
}

# Its members can change the settings.
resource "aws_cognito_user_group" "admins" {
  name         = "admins"
  user_pool_id = aws_cognito_user_pool.this.id
}

output "user_pool" {
  value = {
    id  = aws_cognito_user_pool.this.id
    arn = aws_cognito_user_pool.this.arn
  }
}

output "settings_scope" {
  value = "crm/settings"
}

output "issuer" {
  value = "https://cognito-idp.${var.region}.amazonaws.com/${aws_cognito_user_pool.this.id}"
}

output "read_scope" {
  value = "crm/read"
}

output "client_ids" {
  value = { for name, client in aws_cognito_user_pool_client.this : name => client.id }
}

output "sign_in_url" {
  value = "https://${aws_cognito_user_pool_domain.this.domain}.auth.${var.region}.amazoncognito.com"
}
