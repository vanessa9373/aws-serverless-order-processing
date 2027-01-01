resource "aws_cloudwatch_metric_alarm" "dlq_not_empty" {
  alarm_name          = "${var.project_name}-${var.environment}-dlq-not-empty"
  alarm_description   = "Fires when any message lands in the DLQ — every DLQ message represents an order that failed processing after ${var.sqs_max_receive_count} attempts and needs manual replay/investigation."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.orders_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "process_order_errors" {
  alarm_name          = "${var.project_name}-${var.environment}-process-order-errors"
  alarm_description   = "process_order Lambda error rate — distinct from DLQ depth, catches errors even before maxReceiveCount is exhausted."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.process_order.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 5
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "validate_order_4xx" {
  alarm_name          = "${var.project_name}-${var.environment}-validate-order-4xx-rate"
  alarm_description   = "High client-error rate on order submission — could mean a client integration bug (bad schema), not a system failure, but worth knowing about."
  namespace           = "AWS/ApiGateway"
  metric_name         = "4xx"
  dimensions          = { ApiId = aws_apigatewayv2_api.orders_api.id }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 20
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "outbox_publisher_errors" {
  alarm_name          = "${var.project_name}-${var.environment}-outbox-publisher-errors"
  alarm_description   = "outbox_publisher Lambda errors — a stream record failed processing and may leave an outbox event undelivered or pending retry."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.outbox_publisher.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "outbox_publisher_throttles" {
  alarm_name          = "${var.project_name}-${var.environment}-outbox-publisher-throttles"
  alarm_description   = "outbox_publisher Lambda throttles — invocations are being rejected, delaying outbox delivery."
  namespace           = "AWS/Lambda"
  metric_name         = "Throttles"
  dimensions          = { FunctionName = aws_lambda_function.outbox_publisher.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "outbox_publisher_iterator_age" {
  alarm_name          = "${var.project_name}-${var.environment}-outbox-publisher-iterator-age"
  alarm_description   = "outbox_publisher stream iterator age exceeds 60 seconds — outbox events are not being delivered promptly."
  namespace           = "AWS/Lambda"
  metric_name         = "IteratorAge"
  dimensions          = { FunctionName = aws_lambda_function.outbox_publisher.function_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 60000
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "outbox_publisher_dlq_not_empty" {
  alarm_name          = "${var.project_name}-${var.environment}-outbox-publisher-dlq-not-empty"
  alarm_description   = "Fires when a failed outbox publisher invocation is written to outbox_publisher_dlq after 5 retry attempts or record expiry — inspect the stream metadata and replay PENDING outbox records."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.outbox_publisher_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "notify_errors" {
  alarm_name          = "${var.project_name}-${var.environment}-notify-errors"
  alarm_description   = "notify Lambda errors — a notification stream record failed processing and may be pending retry or headed to notification_dlq. Inspect notify CloudWatch Logs by correlation_id/order_id for troubleshooting."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.notify.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "notify_iterator_age" {
  alarm_name          = "${var.project_name}-${var.environment}-notify-iterator-age"
  alarm_description   = "notify stream iterator age exceeds 60 seconds — order confirmation notifications are not being published promptly."
  namespace           = "AWS/Lambda"
  metric_name         = "IteratorAge"
  dimensions          = { FunctionName = aws_lambda_function.notify.function_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 60000
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "notification_dlq_not_empty" {
  alarm_name          = "${var.project_name}-${var.environment}-notification-dlq-not-empty"
  alarm_description   = "Fires when a failed notification stream record is written to notification_dlq after 5 retry attempts or record expiry — inspect the stream metadata and follow the notification replay runbook (delivery is at-least-once)."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = aws_sqs_queue.notification_dlq.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

# Phase 8.3: missing-coverage alarms. These complement (do not duplicate) the
# existing alarms above: API 5xx covers backend integration failures/timeouts
# distinct from 4xx; process_order throttles covers invocation rejections
# before errors/DLQ; orders_queue age covers backlog while messages are still
# in the queue; orders table throttles covers the critical write path.
resource "aws_cloudwatch_metric_alarm" "api_gateway_5xx" {
  alarm_name          = "${var.project_name}-${var.environment}-api-gateway-5xx"
  alarm_description   = "API Gateway 5xx responses — backend integration failures or timeouts; inspect API Gateway access logs and Lambda errors for the affected route."
  namespace           = "AWS/ApiGateway"
  metric_name         = "5xx"
  dimensions          = { ApiId = aws_apigatewayv2_api.orders_api.id }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = var.api_5xx_alarm_threshold
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "process_order_throttles" {
  alarm_name          = "${var.project_name}-${var.environment}-process-order-throttles"
  alarm_description   = "process_order Lambda throttles — invocations rejected by concurrency limits delay order processing and can grow the orders queue backlog."
  namespace           = "AWS/Lambda"
  metric_name         = "Throttles"
  dimensions          = { FunctionName = aws_lambda_function.process_order.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = var.lambda_throttles_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "orders_queue_oldest_message_age" {
  alarm_name          = "${var.project_name}-${var.environment}-orders-queue-oldest-message-age"
  alarm_description   = "Orders queue oldest message age exceeds the threshold — messages are waiting longer than expected. SQS age covers queued messages only; it does not detect queued orders whose outbox event never reached SQS or PENDING outbox records (see scripts/check_stuck_orders.py)."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateAgeOfOldestMessage"
  dimensions          = { QueueName = aws_sqs_queue.orders_queue.name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = var.orders_queue_age_alarm_seconds
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}

resource "aws_cloudwatch_metric_alarm" "orders_table_throttles" {
  alarm_name          = "${var.project_name}-${var.environment}-orders-table-throttles"
  alarm_description   = "Orders DynamoDB table throttled requests — reads or writes are being rate-limited; check table capacity, hot keys, and retry behavior. Other tables are shown on the dashboard."
  namespace           = "AWS/DynamoDB"
  metric_name         = "ThrottledRequests"
  dimensions          = { TableName = aws_dynamodb_table.orders.name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = var.dynamodb_throttles_alarm_threshold
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]
  tags                = var.tags
}
