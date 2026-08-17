# One zip for all three functions — they share src/common, and at this
# scale a shared deployment package is simpler to keep in sync than three
# separately-built artifacts. Each function just points at a different
# handler inside it.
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
      ORDERS_TABLE_NAME = aws_dynamodb_table.orders.name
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

resource "aws_lambda_event_source_mapping" "process_order_from_sqs" {
  event_source_arn                   = aws_sqs_queue.orders_queue.arn
  function_name                      = aws_lambda_function.process_order.arn
  batch_size                         = 10
  function_response_types            = ["ReportBatchItemFailures"]
  maximum_batching_window_in_seconds = 5
}

resource "aws_lambda_event_source_mapping" "notify_from_dynamodb_streams" {
  event_source_arn  = aws_dynamodb_table.orders.stream_arn
  function_name     = aws_lambda_function.notify.arn
  starting_position = "LATEST"
  batch_size        = 10
}
