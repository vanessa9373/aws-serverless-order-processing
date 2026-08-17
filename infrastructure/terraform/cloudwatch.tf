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
  alarm_actions       = [aws_sns_topic.order_notifications.arn]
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
  alarm_actions       = [aws_sns_topic.order_notifications.arn]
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
  alarm_actions       = [aws_sns_topic.order_notifications.arn]
  tags                = var.tags
}
