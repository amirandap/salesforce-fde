variable "name" { type = string }
variable "kms_key_arn" { type = string }
variable "log_retention_days" { type = number }

variable "throttle" {
  type = object({
    burst           = number
    rate_per_second = number
  })
}

variable "auth" {
  type = object({
    issuer     = string
    client_ids = list(string)
    scope      = string
  })
}

variable "function" {
  type = object({
    name       = string
    alias      = string
    invoke_arn = string
  })
}

resource "aws_apigatewayv2_api" "this" {
  name          = var.name
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_authorizer" "token" {
  api_id           = aws_apigatewayv2_api.this.id
  name             = "access-token"
  authorizer_type  = "JWT"
  identity_sources = ["$request.header.Authorization"]

  # A token bound to this server carries its address in aud. Without aud, client_id is checked.
  jwt_configuration {
    issuer   = var.auth.issuer
    audience = concat(["${aws_apigatewayv2_api.this.api_endpoint}/mcp"], var.auth.client_ids)
  }
}

resource "aws_apigatewayv2_integration" "function" {
  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = var.function.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "mcp" {
  api_id               = aws_apigatewayv2_api.this.id
  route_key            = "ANY /mcp"
  target               = "integrations/${aws_apigatewayv2_integration.function.id}"
  authorization_type   = "JWT"
  authorizer_id        = aws_apigatewayv2_authorizer.token.id
  authorization_scopes = [var.auth.scope]
}

# Tells a client where to sign in, so it has to answer before there is a token.
resource "aws_apigatewayv2_route" "metadata" {
  #checkov:skip=CKV_AWS_309:Public by definition, RFC 9728. It returns no Salesforce data

  api_id             = aws_apigatewayv2_api.this.id
  route_key          = "GET /.well-known/oauth-protected-resource/mcp"
  target             = "integrations/${aws_apigatewayv2_integration.function.id}"
  authorization_type = "NONE"
}

module "logs" {
  source = "../logs"

  name           = "/aws/apigateway/${var.name}"
  kms_key_arn    = var.kms_key_arn
  retention_days = var.log_retention_days
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.this.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit   = var.throttle.burst
    throttling_rate_limit    = var.throttle.rate_per_second
    detailed_metrics_enabled = true
  }

  access_log_settings {
    destination_arn = module.logs.arn
    format = jsonencode({
      time            = "$context.requestTime"
      request_id      = "$context.requestId"
      route           = "$context.routeKey"
      status          = "$context.status"
      latency_ms      = "$context.responseLatency"
      client          = "$context.authorizer.claims.client_id"
      user            = "$context.authorizer.claims.sub"
      auth_error      = "$context.authorizer.error"
      function_error  = "$context.integrationErrorMessage"
      function_status = "$context.integrationStatus"
    })
  }
}

resource "aws_lambda_permission" "api" {
  for_each = toset([aws_apigatewayv2_route.mcp.route_key, aws_apigatewayv2_route.metadata.route_key])

  statement_id  = "api-${substr(sha256(each.key), 0, 8)}"
  action        = "lambda:InvokeFunction"
  function_name = var.function.name
  qualifier     = var.function.alias
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/*${split(" ", each.key)[1]}"
}

output "endpoint" {
  description = "Base URL, known before the function exists."
  value       = aws_apigatewayv2_api.this.api_endpoint
}

output "authorization" {
  description = "How each route is protected, for tests."
  value = {
    for route in [aws_apigatewayv2_route.mcp, aws_apigatewayv2_route.metadata] :
    route.route_key => route.authorization_type
  }
}
