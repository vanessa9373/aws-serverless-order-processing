# CloudWatch observability for the live FlashRush pipeline.
#
# One dashboard is created per environment (the environment is part of the
# resource name and every custom metric dimension). Native service metrics are
# preferred wherever they exist; custom metrics are limited to:
# - CloudWatch EMF business metrics emitted by the order handlers
#   (FlashRush/Business namespace)
# - ApiGateway429Count from the access-log metric filter below
# - three stuck-order metrics published by scripts/check_stuck_orders.py
#   when run with --publish-metrics (FlashRush/Operational namespace)
locals {
  business_metrics_namespace    = "FlashRush/Business"
  operational_metrics_namespace = "FlashRush/Operational"

  dashboard_name = "${var.project_name}-${var.environment}-flashrush"

  lambda_functions = [
    { label = "validate_order", name = aws_lambda_function.validate_order.function_name },
    { label = "process_order", name = aws_lambda_function.process_order.function_name },
    { label = "notify", name = aws_lambda_function.notify.function_name },
    { label = "inventory", name = aws_lambda_function.inventory.function_name },
    { label = "inventory_admin", name = aws_lambda_function.inventory_admin.function_name },
    { label = "place_order", name = aws_lambda_function.place_order.function_name },
    { label = "outbox_publisher", name = aws_lambda_function.outbox_publisher.function_name },
    { label = "order_status", name = aws_lambda_function.order_status.function_name },
  ]

  sqs_queues = [
    { label = "orders_queue", name = aws_sqs_queue.orders_queue.name },
    { label = "orders_dlq", name = aws_sqs_queue.orders_dlq.name },
    { label = "outbox_publisher_dlq", name = aws_sqs_queue.outbox_publisher_dlq.name },
    { label = "notification_dlq", name = aws_sqs_queue.notification_dlq.name },
  ]

  dlq_queues = [
    { label = "orders_dlq", name = aws_sqs_queue.orders_dlq.name },
    { label = "outbox_publisher_dlq", name = aws_sqs_queue.outbox_publisher_dlq.name },
    { label = "notification_dlq", name = aws_sqs_queue.notification_dlq.name },
  ]

  dynamodb_tables = [
    { label = "orders", name = aws_dynamodb_table.orders.name },
    { label = "inventory", name = aws_dynamodb_table.inventory.name },
    { label = "idempotency", name = aws_dynamodb_table.idempotency.name },
    { label = "outbox", name = aws_dynamodb_table.outbox.name },
  ]

  lambda_invocation_metrics = [
    for fn in local.lambda_functions : [
      "AWS/Lambda", "Invocations", "FunctionName", fn.name,
      { label = fn.label, stat = "Sum" },
    ]
  ]
  lambda_error_metrics = [
    for fn in local.lambda_functions : [
      "AWS/Lambda", "Errors", "FunctionName", fn.name,
      { label = fn.label, stat = "Sum" },
    ]
  ]
  lambda_throttle_metrics = [
    for fn in local.lambda_functions : [
      "AWS/Lambda", "Throttles", "FunctionName", fn.name,
      { label = fn.label, stat = "Sum" },
    ]
  ]
  lambda_duration_metrics = [
    for fn in local.lambda_functions : [
      "AWS/Lambda", "Duration", "FunctionName", fn.name,
      { label = fn.label, stat = "Average" },
    ]
  ]
  lambda_concurrent_metrics = [
    for fn in local.lambda_functions : [
      "AWS/Lambda", "ConcurrentExecutions", "FunctionName", fn.name,
      { label = fn.label, stat = "Maximum" },
    ]
  ]

  sqs_visible_metrics = [
    for queue in local.sqs_queues : [
      "AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", queue.name,
      { label = queue.label, stat = "Maximum" },
    ]
  ]
  sqs_oldest_message_age_metrics = [
    for queue in local.sqs_queues : [
      "AWS/SQS", "ApproximateAgeOfOldestMessage", "QueueName", queue.name,
      { label = queue.label, stat = "Maximum" },
    ]
  ]
  dlq_depth_metrics = [
    for queue in local.dlq_queues : [
      "AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", queue.name,
      { label = queue.label, stat = "Maximum" },
    ]
  ]

  dynamodb_throttle_metrics = [
    for table in local.dynamodb_tables : [
      "AWS/DynamoDB", "ThrottledRequests", "TableName", table.name,
      { label = table.label, stat = "Sum" },
    ]
  ]
  dynamodb_system_error_metrics = [
    for table in local.dynamodb_tables : [
      "AWS/DynamoDB", "SystemErrors", "TableName", table.name,
      { label = table.label, stat = "Sum" },
    ]
  ]

  dashboard_widgets = [
    {
      type   = "text"
      x      = 0
      y      = 0
      width  = 24
      height = 2
      properties = {
        markdown = "## FlashRush observability dashboard (${var.environment})\n\nSections: **A** API Gateway, **B** Lambda, **C** SQS, **D** DynamoDB, **E** Stream processing, **F** Business metrics (EMF namespace `${local.business_metrics_namespace}`), **G** Stuck-order checks (on-demand script metrics, namespace `${local.operational_metrics_namespace}`).\n\nSQS oldest-message age covers queued messages only; it does not detect queued orders whose outbox event never reached SQS or PENDING outbox records. Use `scripts/check_stuck_orders.py` for the DynamoDB checks. `PendingOutboxEvents` and the section G metrics have no data until that script runs with `--publish-metrics`."
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 2
      width  = 12
      height = 6
      properties = {
        title  = "A. API Gateway — Request count (Count)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          ["AWS/ApiGateway", "Count", "ApiId", aws_apigatewayv2_api.orders_api.id, { label = "Requests", stat = "Sum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 2
      width  = 12
      height = 6
      properties = {
        title  = "A. API Gateway — 4xx and 5xx responses"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          ["AWS/ApiGateway", "4xx", "ApiId", aws_apigatewayv2_api.orders_api.id, { label = "4xx", stat = "Sum" }],
          ["AWS/ApiGateway", "5xx", "ApiId", aws_apigatewayv2_api.orders_api.id, { label = "5xx", stat = "Sum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 8
      width  = 12
      height = 6
      properties = {
        title  = "A. API Gateway — 429/throttled responses (access-log metric filter)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          [local.operational_metrics_namespace, "ApiGateway429Count", "Environment", var.environment, { label = "429 responses", stat = "Sum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 8
      width  = 12
      height = 6
      properties = {
        title  = "A. API Gateway — Latency (Average and P95, milliseconds)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Average"
        metrics = [
          ["AWS/ApiGateway", "Latency", "ApiId", aws_apigatewayv2_api.orders_api.id, { label = "Average latency", stat = "Average" }],
          ["AWS/ApiGateway", "Latency", "ApiId", aws_apigatewayv2_api.orders_api.id, { label = "P95 latency", stat = "p95" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 14
      width  = 12
      height = 6
      properties = {
        title   = "B. Lambda — Invocations (all 8 functions)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Sum"
        metrics = local.lambda_invocation_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 14
      width  = 12
      height = 6
      properties = {
        title   = "B. Lambda — Errors (all 8 functions)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Sum"
        metrics = local.lambda_error_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 20
      width  = 12
      height = 6
      properties = {
        title   = "B. Lambda — Throttles (all 8 functions)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Sum"
        metrics = local.lambda_throttle_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 20
      width  = 12
      height = 6
      properties = {
        title   = "B. Lambda — Duration (average milliseconds, all 8 functions)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Average"
        metrics = local.lambda_duration_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 26
      width  = 24
      height = 6
      properties = {
        title   = "B. Lambda — Concurrent executions (max, all 8 functions)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Maximum"
        metrics = local.lambda_concurrent_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 32
      width  = 12
      height = 6
      properties = {
        title   = "C. SQS — Visible messages (orders_queue + DLQs)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Maximum"
        metrics = local.sqs_visible_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 32
      width  = 12
      height = 6
      properties = {
        title   = "C. SQS — Oldest message age (seconds, orders_queue + DLQs)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Maximum"
        metrics = local.sqs_oldest_message_age_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 38
      width  = 12
      height = 6
      properties = {
        title   = "C. SQS — DLQ depth (visible messages)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Maximum"
        metrics = local.dlq_depth_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "text"
      x      = 12
      y      = 38
      width  = 12
      height = 6
      properties = {
        markdown = "### C. SQS caveat\n\n`ApproximateAgeOfOldestMessage` only measures messages waiting in the queue. It does **not** detect queued DynamoDB orders whose outbox event never reached SQS, or `PENDING` outbox records. Use `scripts/check_stuck_orders.py` and the stuck-order procedure in `docs/operations-runbook.md` for those. The `dlq-not-empty` alarm already covers messages sent to `orders_dlq`."
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 44
      width  = 12
      height = 6
      properties = {
        title   = "D. DynamoDB — Throttled requests (orders, inventory, idempotency, outbox)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Sum"
        metrics = local.dynamodb_throttle_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 44
      width  = 12
      height = 6
      properties = {
        title   = "D. DynamoDB — System errors (orders, inventory, idempotency, outbox)"
        region  = var.aws_region
        view    = "timeSeries"
        period  = 300
        stat    = "Sum"
        metrics = local.dynamodb_system_error_metrics
        yAxis   = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 50
      width  = 24
      height = 6
      properties = {
        title  = "E. Stream processing — IteratorAge (milliseconds; outbox stream via outbox_publisher, orders stream via notify)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Maximum"
        metrics = [
          ["AWS/Lambda", "IteratorAge", "FunctionName", aws_lambda_function.outbox_publisher.function_name, { label = "outbox stream (outbox_publisher)", stat = "Maximum" }],
          ["AWS/Lambda", "IteratorAge", "FunctionName", aws_lambda_function.notify.function_name, { label = "orders stream (notify)", stat = "Maximum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 56
      width  = 12
      height = 6
      properties = {
        title  = "F. Business metrics — Orders submitted and confirmed"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          [local.business_metrics_namespace, "OrdersSubmitted", "Environment", var.environment, { label = "Orders submitted", stat = "Sum" }],
          [local.business_metrics_namespace, "OrdersConfirmed", "Environment", var.environment, { label = "Orders confirmed", stat = "Sum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 56
      width  = 12
      height = 6
      properties = {
        title  = "F. Business metrics — Expected order rejections (Outcome)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          [local.business_metrics_namespace, "OrderRejections", "Environment", var.environment, "Outcome", "out_of_stock", { label = "Out of stock", stat = "Sum" }],
          [local.business_metrics_namespace, "OrderRejections", "Environment", var.environment, "Outcome", "price_changed", { label = "Price changed", stat = "Sum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 62
      width  = 12
      height = 6
      properties = {
        title  = "F. Business metrics — Idempotency conflicts and duplicate order replays"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Sum"
        metrics = [
          [local.business_metrics_namespace, "IdempotencyConflicts", "Environment", var.environment, { label = "Idempotency conflicts", stat = "Sum" }],
          [local.business_metrics_namespace, "DuplicateOrderReplays", "Environment", var.environment, { label = "Duplicate order replays", stat = "Sum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "metric"
      x      = 12
      y      = 62
      width  = 12
      height = 6
      properties = {
        title  = "F. Business metrics — Pending outbox events (script-published gauge)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Maximum"
        metrics = [
          [local.business_metrics_namespace, "PendingOutboxEvents", "Environment", var.environment, { label = "Pending outbox events", stat = "Maximum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "text"
      x      = 0
      y      = 68
      width  = 24
      height = 2
      properties = {
        markdown = "Business metrics are emitted as CloudWatch EMF events from `place_order` and `process_order` (namespace `${local.business_metrics_namespace}`, dimensions `Environment` and optionally `Outcome`). Expected rejections are counted separately from Lambda errors/infrastructure failures. `PendingOutboxEvents` comes from `scripts/check_stuck_orders.py --publish-metrics`; it has no data until that script runs in the deployed account."
      }
    },
    {
      type   = "metric"
      x      = 0
      y      = 70
      width  = 12
      height = 6
      properties = {
        title  = "G. Stuck-order checks (script-published metrics)"
        region = var.aws_region
        view   = "timeSeries"
        period = 300
        stat   = "Maximum"
        metrics = [
          [local.operational_metrics_namespace, "StuckQueuedOrders", "Environment", var.environment, { label = "Stuck queued orders", stat = "Maximum" }],
          [local.operational_metrics_namespace, "StuckPendingOutboxEvents", "Environment", var.environment, { label = "Stale pending outbox events", stat = "Maximum" }],
        ]
        yAxis = { left = { min = 0 } }
      }
    },
    {
      type   = "text"
      x      = 12
      y      = 70
      width  = 12
      height = 6
      properties = {
        markdown = "### G. Stuck-order detection\n\n`scripts/check_stuck_orders.py` scans DynamoDB for old `queued` orders and old `PENDING` outbox records and reports `orders_dlq` depth. Run on demand or schedule it externally with `--publish-metrics` (no scheduler is created by Terraform). `SQS ApproximateAgeOfOldestMessage` alone does not cover these states."
      }
    },
  ]
}

# API Gateway HTTP APIs do not publish a separate native 429/throttle count
# metric. The $default stage access-log format (api_gateway.tf) is JSON with a
# `status` field, so this metric filter counts 429 responses from that log
# group without adding any customer/order identifiers as dimensions.
# Limitations: only counts requests that reach the access-log stage; no data
# appears until a 429 occurs (dashboard shows no series/zero); the filter is a
# custom metric with a small monthly cost.
resource "aws_cloudwatch_log_metric_filter" "api_gateway_429" {
  name           = "${var.project_name}-${var.environment}-api-gateway-429"
  log_group_name = aws_cloudwatch_log_group.api_gateway.name
  pattern        = "{ $.status = \"429\" }"

  metric_transformation {
    name      = "ApiGateway429Count"
    namespace = local.operational_metrics_namespace
    value     = "1"
    unit      = "Count"
    dimensions = {
      Environment = var.environment
    }
  }
}

resource "aws_cloudwatch_dashboard" "flashrush" {
  dashboard_name = local.dashboard_name
  dashboard_body = jsonencode({
    widgets = local.dashboard_widgets
  })
}
