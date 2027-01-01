# One zip for all functions — they share src/common, and at this scale a
# shared deployment package is simpler to keep in sync than separate
# artifacts. Each function just points at a different handler inside it.
data "archive_file" "lambda_package" {
  type        = "zip"
  source_dir  = "${path.module}/../../src"
  output_path = "${path.module}/build/lambda_package.zip"
}

resource "aws_cloudwatch_log_group" "validate_order" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project\'s threat model.
  name              = "/aws/lambda/${local.validate_order_function_name}"
  retention_in_days = 400 # checkov CKV_AWS_338 wants >=365; 400 is the nearest valid AWS retention value
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "process_order" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project\'s threat model.
  name              = "/aws/lambda/${local.process_order_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "notify" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project\'s threat model.
  name              = "/aws/lambda/${local.notify_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "inventory" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project's threat model.
  name              = "/aws/lambda/${local.inventory_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "inventory_admin" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project's threat model.
  name              = "/aws/lambda/${local.inventory_admin_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "place_order" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project's threat model.
  name              = "/aws/lambda/${local.place_order_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "outbox_publisher" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project's threat model.
  name              = "/aws/lambda/${local.outbox_publisher_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_cloudwatch_log_group" "order_status" {
  # checkov:skip=CKV_AWS_158: CloudWatch Logs are encrypted at rest by
  # default with an AWS-owned key; a customer-managed CMK is optional
  # hardening not justified for this project's threat model.
  name              = "/aws/lambda/${local.order_status_function_name}"
  retention_in_days = 400
  tags              = var.tags
}

resource "aws_lambda_function" "validate_order" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: This function's DLQ is the SQS-level
  # RedrivePolicy (see sqs.tf), not Lambda's own async-invocation
  # dead_letter_config — that mechanism is for SNS/S3/EventBridge-style
  # async triggers, not the SQS poll-based event source mapping used here.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.validate_order_function_name
  role             = aws_iam_role.validate_order.arn
  handler          = "handlers.validate_order.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  # Caps how many concurrent invocations this one function can consume —
  # without this, a traffic spike (or a retry storm from a downstream
  # outage) on any one function can starve the account's shared
  # concurrency pool and take down unrelated Lambdas in the same account.
  reserved_concurrent_executions = 20

  tracing_config {
    mode = "Active" # X-Ray — see docs/observability.md
  }

  environment {
    variables = {
      ORDER_QUEUE_URL = aws_sqs_queue.orders_queue.url
    }
  }

  depends_on = [aws_cloudwatch_log_group.validate_order]
  tags       = var.tags
}

resource "aws_lambda_function" "process_order" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: This function's DLQ is the SQS-level
  # RedrivePolicy (see sqs.tf), not Lambda's own async-invocation
  # dead_letter_config — that mechanism is for SNS/S3/EventBridge-style
  # async triggers, not the SQS poll-based event source mapping used here.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.process_order_function_name
  role             = aws_iam_role.process_order.arn
  handler          = "handlers.process_order.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  reserved_concurrent_executions = 20

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      ORDERS_TABLE_NAME    = aws_dynamodb_table.orders.name
      INVENTORY_TABLE_NAME = aws_dynamodb_table.inventory.name
      ENVIRONMENT          = var.environment
      METRICS_NAMESPACE    = local.business_metrics_namespace
    }
  }

  depends_on = [aws_cloudwatch_log_group.process_order]
  tags       = var.tags
}

resource "aws_lambda_function" "notify" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: This function is triggered by a DynamoDB
  # Streams event source mapping. Failed/exhausted stream records go to the
  # mapping's on-failure destination (notification_dlq in sqs.tf) rather than
  # Lambda's async dead_letter_config; see lambda.tf and ADR-006.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.notify_function_name
  role             = aws_iam_role.notify.arn
  handler          = "handlers.notify.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  reserved_concurrent_executions = 10

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      ORDER_NOTIFICATIONS_TOPIC_ARN = aws_sns_topic.order_notifications.arn
    }
  }

  depends_on = [aws_cloudwatch_log_group.notify]
  tags       = var.tags
}

resource "aws_lambda_function" "inventory" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost)
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: Inventory is invoked synchronously via the
  # read-only API Gateway GET route; it has no async invocation path that
  # would use a Lambda dead-letter queue.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.inventory_function_name
  role             = aws_iam_role.inventory.arn
  handler          = "handlers.inventory.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  reserved_concurrent_executions = 20

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      INVENTORY_TABLE_NAME = aws_dynamodb_table.inventory.name
    }
  }

  depends_on = [aws_cloudwatch_log_group.inventory]
  tags       = var.tags
}

resource "aws_lambda_function" "inventory_admin" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: Inventory administration is invoked
  # synchronously by trusted direct administrative events; it has no async
  # invocation path that would use a Lambda dead-letter queue.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.inventory_admin_function_name
  role             = aws_iam_role.inventory_admin.arn
  handler          = "handlers.inventory_admin.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  # Administrative writes are rare and bounded; keep concurrency small.
  reserved_concurrent_executions = 5

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      INVENTORY_TABLE_NAME = aws_dynamodb_table.inventory.name
    }
  }

  depends_on = [aws_cloudwatch_log_group.inventory_admin]
  tags       = var.tags
}

resource "aws_lambda_function" "place_order" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: Place-order is invoked synchronously via API
  # Gateway; it has no async invocation path that would use a Lambda
  # dead-letter queue.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.place_order_function_name
  role             = aws_iam_role.place_order.arn
  handler          = "handlers.place_order.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  reserved_concurrent_executions = 20

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      ORDERS_TABLE_NAME      = aws_dynamodb_table.orders.name
      IDEMPOTENCY_TABLE_NAME = aws_dynamodb_table.idempotency.name
      INVENTORY_TABLE_NAME   = aws_dynamodb_table.inventory.name
      OUTBOX_TABLE_NAME      = aws_dynamodb_table.outbox.name
      ENVIRONMENT            = var.environment
      METRICS_NAMESPACE      = local.business_metrics_namespace
    }
  }

  depends_on = [aws_cloudwatch_log_group.place_order]
  tags       = var.tags
}

resource "aws_lambda_function" "outbox_publisher" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: This function's failure destination is the
  # event source mapping's on_failure destination (outbox_publisher_dlq,
  # configured below), not Lambda's async dead_letter_config — that
  # mechanism is for SNS/S3/EventBridge-style async triggers.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.outbox_publisher_function_name
  role             = aws_iam_role.outbox_publisher.arn
  handler          = "handlers.outbox_publisher.lambda_handler"
  runtime          = "python3.12"
  timeout          = 30
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  # Bounded concurrency suitable for stream processing: caps how many
  # parallel batches this function can run without starving other Lambdas.
  reserved_concurrent_executions = 10

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      OUTBOX_TABLE_NAME = aws_dynamodb_table.outbox.name
      ORDER_QUEUE_URL   = aws_sqs_queue.orders_queue.url
    }
  }

  depends_on = [aws_cloudwatch_log_group.outbox_publisher]
  tags       = var.tags
}

resource "aws_lambda_function" "order_status" {
  # checkov:skip=CKV_AWS_117: No VPC — this project's cost-safety rules
  # explicitly avoid NAT Gateways for ordinary use (~$32+/month fixed cost
  # for a resource this Lambda doesn't otherwise need; it only talks to
  # AWS service APIs, which are reachable without a VPC).
  # checkov:skip=CKV_AWS_116: Order-status is invoked synchronously via API
  # Gateway; it has no async invocation path that would use a Lambda
  # dead-letter queue.
  # checkov:skip=CKV_AWS_173: Lambda environment variables are encrypted at
  # rest with the AWS-managed key by default; a customer-managed CMK is
  # optional defense-in-depth not justified for this project's threat model
  # (see docs/security.md).
  # checkov:skip=CKV_AWS_272: Code signing requires a separate AWS Signer
  # profile and signing pipeline — disproportionate operational overhead
  # for a portfolio-scale project.
  function_name    = local.order_status_function_name
  role             = aws_iam_role.order_status.arn
  handler          = "handlers.order_status.lambda_handler"
  runtime          = "python3.12"
  timeout          = var.lambda_timeout_seconds
  memory_size      = var.lambda_memory_mb
  filename         = data.archive_file.lambda_package.output_path
  source_code_hash = data.archive_file.lambda_package.output_base64sha256

  reserved_concurrent_executions = 20

  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      ORDERS_TABLE_NAME = aws_dynamodb_table.orders.name
    }
  }

  depends_on = [aws_cloudwatch_log_group.order_status]
  tags       = var.tags
}

resource "aws_lambda_event_source_mapping" "process_order_from_sqs" {
  event_source_arn                   = aws_sqs_queue.orders_queue.arn
  function_name                      = aws_lambda_function.process_order.arn
  batch_size                         = 10
  function_response_types            = ["ReportBatchItemFailures"]
  maximum_batching_window_in_seconds = 5
}

resource "aws_lambda_event_source_mapping" "notify_from_dynamodb_streams" {
  event_source_arn               = aws_dynamodb_table.orders.stream_arn
  function_name                  = aws_lambda_function.notify.arn
  starting_position              = "LATEST"
  batch_size                     = 10
  function_response_types        = ["ReportBatchItemFailures"]
  maximum_retry_attempts         = 5
  maximum_record_age_in_seconds  = 3600
  bisect_batch_on_function_error = true

  destination_config {
    on_failure {
      destination_arn = aws_sqs_queue.notification_dlq.arn
    }
  }
}

resource "aws_lambda_event_source_mapping" "outbox_publisher_from_dynamodb_streams" {
  event_source_arn               = aws_dynamodb_table.outbox.stream_arn
  function_name                  = aws_lambda_function.outbox_publisher.arn
  starting_position              = "TRIM_HORIZON"
  batch_size                     = 10
  function_response_types        = ["ReportBatchItemFailures"]
  maximum_retry_attempts         = 5
  maximum_record_age_in_seconds  = 3600
  bisect_batch_on_function_error = true

  destination_config {
    on_failure {
      destination_arn = aws_sqs_queue.outbox_publisher_dlq.arn
    }
  }
}
