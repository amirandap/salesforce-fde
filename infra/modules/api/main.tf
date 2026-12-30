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
  })
}

variable "routes" {
  description = "Which function answers each route. Without a scope the route is public."
  type = map(object({
    function = string
    scope    = optional(string)
  }))
}

variable "functions" {
  type = map(object({
    name       = string
    alias      = string
    invoke_arn = string
  }))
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

resource "aws_apigatewayv2_integration" "this" {
  for_each = var.functions

  api_id                 = aws_apigatewayv2_api.this.id
  integration_type       = "AWS_PROXY"
  integration_uri        = each.value.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "this" {
  #checkov:skip=CKV_AWS_309:The public routes are named and explained where they are declared
  for_each = var.routes

  api_id               = aws_apigatewayv2_api.this.id
  route_key            = each.key
  target               = "integrations/${aws_apigatewayv2_integration.this[each.value.function].id}"
  authorization_type   = each.value.scope == null ? "NONE" : "JWT"
  authorizer_id        = each.value.scope == null ? null : aws_apigatewayv2_authorizer.token.id
  authorization_scopes = each.value.scope == null ? null : [each.value.scope]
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
  for_each = var.routes

  statement_id  = "api-${substr(sha256(each.key), 0, 8)}"
  action        = "lambda:InvokeFunction"
  function_name = var.functions[each.value.function].name
  qualifier     = var.functions[each.value.function].alias
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.this.execution_arn}/*/${replace(replace(each.key, "ANY ", "*"), "/ |{[^}]+}/", "*")}"
}

output "endpoint" {
  description = "Base URL, known before the function exists."
  value       = aws_apigatewayv2_api.this.api_endpoint
}

output "public_routes" {
  description = "Routes that answer without a token, for tests."
  value       = [for route in aws_apigatewayv2_route.this : route.route_key if route.authorization_type == "NONE"]
}

output "id" {
  value = aws_apigatewayv2_api.this.id
}
