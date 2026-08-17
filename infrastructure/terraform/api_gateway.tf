# HTTP API (not REST API): ~70% cheaper per request, and this endpoint
# needs nothing REST API offers that HTTP API doesn't (no usage plans /
# API keys required for this project's scope).
resource "aws_apigatewayv2_api" "orders_api" {
  name          = "${var.project_name}-${var.environment}-orders-api"
  protocol_type = "HTTP"
  tags          = var.tags
}

resource "aws_apigatewayv2_stage" "default" {
  api_id      = aws_apigatewayv2_api.orders_api.id
  name        = "$default"
  auto_deploy = true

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

resource "aws_apigatewayv2_integration" "validate_order" {
  api_id                 = aws_apigatewayv2_api.orders_api.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.validate_order.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "post_orders" {
  api_id    = aws_apigatewayv2_api.orders_api.id
  route_key = "POST /orders"
  target    = "integrations/${aws_apigatewayv2_integration.validate_order.id}"

  # checkov:skip=CKV_AWS_309: Intentionally unauthenticated for this portfolio
  # build — see docs/security.md and docs/limitations.md. A production
  # deployment would add a JWT (Cognito) or IAM authorizer here; that's
  # explicitly out of scope for what this project demonstrates (the order
  # processing pipeline itself), not an oversight.
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "allow_api_gateway" {
  statement_id  = "AllowAPIGatewayInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.validate_order.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.orders_api.execution_arn}/*/*/orders"
}
