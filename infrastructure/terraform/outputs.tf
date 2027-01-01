output "api_endpoint" {
  description = "Base URL for JWT-authenticated HTTP API routes (POST /sales/{sale_id}/orders, GET /orders/{order_id}, GET /sales/{sale_id}/inventory)"
  value       = aws_apigatewayv2_api.orders_api.api_endpoint
}

output "cognito_user_pool_id" {
  description = "Cognito user pool ID backing the HTTP API JWT authorizer"
  value       = aws_cognito_user_pool.customers.id
}

output "cognito_app_client_id" {
  description = "Public Cognito app client ID (no client secret)"
  value       = aws_cognito_user_pool_client.customers_app.id
}

output "cognito_resource_server_identifier" {
  description = "Cognito resource server identifier prefix for orders:write, orders:read, and inventory:read scopes"
  value       = aws_cognito_resource_server.orders_api.identifier
}

output "orders_queue_url" {
  value = aws_sqs_queue.orders_queue.url
}

output "orders_dlq_url" {
  value = aws_sqs_queue.orders_dlq.url
}

output "orders_table_name" {
  value = aws_dynamodb_table.orders.name
}

output "order_notifications_topic_arn" {
  value = aws_sns_topic.order_notifications.arn
}

output "order_operations_alerts_topic_arn" {
  description = "Dedicated SNS topic for operational CloudWatch alarms (never customer notifications)"
  value       = aws_sns_topic.order_operations_alerts.arn
}

output "notification_dlq_url" {
  description = "SQS DLQ for failed/exhausted notify DynamoDB Streams records"
  value       = aws_sqs_queue.notification_dlq.url
}

output "cloudwatch_dashboard_name" {
  description = "Environment-specific CloudWatch observability dashboard name"
  value       = aws_cloudwatch_dashboard.flashrush.dashboard_name
}
