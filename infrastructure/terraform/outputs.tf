output "api_endpoint" {
  description = "Base URL — POST {this}/orders to submit an order"
  value       = aws_apigatewayv2_api.orders_api.api_endpoint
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
