# HTTP API (not REST API): ~70% cheaper per request, and this endpoint
# needs nothing REST API offers that HTTP API doesn't (no usage plans /
# API keys required for this project's scope).
#
# WAF limitation: AWS WAF cannot be attached directly to an API Gateway HTTP
# API. A production deployment that needs managed rules/rate-based WAF rules
# must place CloudFront (with WAF) in front of this API or use a REST API with
# a WAF association. Native HTTP API route throttling is configured on the
# stage below; see docs/security.md.
resource "aws_apigatewayv2_api" "orders_api" {
  name          = "${var.project_name}-${var.environment}-orders-api"
  protocol_type = "HTTP"
  tags          = var.tags
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.orders_api.id
  name        = "$default"
  auto_deploy = true

  default_route_settings {
    throttling_burst_limit = var.api_throttle_burst_limit
    throttling_rate_limit  = var.api_throttle_rate_limit
  }

  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.api_gateway.arn
    format = jsonencode({
      requestId               = "$context.requestId"
      routeKey                = "$context.routeKey"
      status                  = "$context.status"
      responseLength          = "$context.responseLength"
      integrationErrorMessage = "$context.integrationErrorMessage"
    })
  }

  tags = var.tags
}

resource "aws_cloudwatch_log_group" "api_gateway" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project\'s threat model.
  name              = "/aws/apigateway/${var.project_name}-${var.environment}-orders-api"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_apigatewayv2_integration" "inventory" {
  api_id                 = aws_apigatewayv2_api.orders_api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.inventory.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "get_sale_inventory" {
  api_id               = aws_apigatewayv2_api.orders_api.id
  route_key            = "GET /sales/{sale_id}/inventory"
  target               = "integrations/${aws_apigatewayv2_integration.inventory.id}"
  authorization_type   = "JWT"
  authorizer_id        = aws_apigatewayv2_authorizer.cognito_jwt.id
  authorization_scopes = [local.inventory_read_scope]
}

resource "aws_lambda_permission" "allow_api_gateway_inventory" {
  statement_id  = "AllowAPIGatewayInvokeInventory"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.inventory.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.orders_api.execution_arn}/*/GET/sales/*/inventory"
}

resource "aws_apigatewayv2_integration" "place_order" {
  api_id                 = aws_apigatewayv2_api.orders_api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.place_order.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "post_sale_orders" {
  api_id               = aws_apigatewayv2_api.orders_api.id
  route_key            = "POST /sales/{sale_id}/orders"
  target               = "integrations/${aws_apigatewayv2_integration.place_order.id}"
  authorization_type   = "JWT"
  authorizer_id        = aws_apigatewayv2_authorizer.cognito_jwt.id
  authorization_scopes = [local.orders_write_scope]
}

resource "aws_lambda_permission" "allow_api_gateway_place_order" {
  statement_id  = "AllowAPIGatewayInvokePlaceOrder"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.place_order.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.orders_api.execution_arn}/*/POST/sales/*/orders"
}

resource "aws_apigatewayv2_integration" "order_status" {
  api_id                 = aws_apigatewayv2_api.orders_api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.order_status.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "get_order_status" {
  api_id               = aws_apigatewayv2_api.orders_api.id
  route_key            = "GET /orders/{order_id}"
  target               = "integrations/${aws_apigatewayv2_integration.order_status.id}"
  authorization_type   = "JWT"
  authorizer_id        = aws_apigatewayv2_authorizer.cognito_jwt.id
  authorization_scopes = [local.orders_read_scope]
}

resource "aws_lambda_permission" "allow_api_gateway_order_status" {
  statement_id  = "AllowAPIGatewayInvokeOrderStatus"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.order_status.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.orders_api.execution_arn}/*/GET/orders/*"
}
