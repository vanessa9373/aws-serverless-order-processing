# One role per Lambda, each scoped to exactly the resources that function
# touches — not a shared "lambda-execution-role" with the union of every
# permission any function needs.

data "aws_caller_identity" "current" {}

locals {
  log_group_arn_prefix = "arn:aws:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group"

  # Defined once here (not read off the aws_lambda_function resources) so
  # each role's policy doesn't create a circular dependency: the Lambda
  # needs the role to exist first, so the role's policy can't depend on
  # the Lambda's computed attributes.
  validate_order_function_name   = "${var.project_name}-${var.environment}-validate-order"
  process_order_function_name    = "${var.project_name}-${var.environment}-process-order"
  notify_function_name           = "${var.project_name}-${var.environment}-notify"
  inventory_function_name        = "${var.project_name}-${var.environment}-inventory"
  inventory_admin_function_name  = "${var.project_name}-${var.environment}-inventory-admin"
  place_order_function_name      = "${var.project_name}-${var.environment}-place-order"
  outbox_publisher_function_name = "${var.project_name}-${var.environment}-outbox-publisher"
  order_status_function_name     = "${var.project_name}-${var.environment}-order-status"
}

data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ---- validate_order: write to SQS only ----

resource "aws_iam_role" "validate_order" {
  name               = "${var.project_name}-${var.environment}-validate-order"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "validate_order" {
  statement {
    sid       = "SendToOrdersQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.orders_queue.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.validate_order_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "validate_order" {
  role   = aws_iam_role.validate_order.id
  policy = data.aws_iam_policy_document.validate_order.json
}

# ---- process_order: read/delete from SQS, write/update orders and reserve
# inventory atomically (transactional UpdateItem/PutItem actions only;
# DynamoDB does not require the separate TransactWriteItems IAM action) ----

resource "aws_iam_role" "process_order" {
  name               = "${var.project_name}-${var.environment}-process-order"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "process_order" {
  statement {
    sid       = "ConsumeOrdersQueue"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.orders_queue.arn]
  }
  statement {
    sid       = "ReadWriteOrdersTable"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.orders.arn]
  }
  statement {
    sid       = "ReadWriteInventoryTable"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.inventory.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.process_order_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "process_order" {
  role   = aws_iam_role.process_order.id
  policy = data.aws_iam_policy_document.process_order.json
}

# ---- notify: read DynamoDB Streams, publish to the customer notification
# SNS topic, and send exhausted/failed stream records to notification_dlq ----

resource "aws_iam_role" "notify" {
  name               = "${var.project_name}-${var.environment}-notify"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "notify" {
  statement {
    sid = "ReadOrdersStream"
    actions = [
      "dynamodb:GetRecords",
      "dynamodb:GetShardIterator",
      "dynamodb:DescribeStream",
      "dynamodb:ListStreams",
    ]
    resources = ["${aws_dynamodb_table.orders.arn}/stream/*"]
  }
  statement {
    sid       = "PublishNotifications"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.order_notifications.arn]
  }
  statement {
    # Event source mapping on-failure destination delivery uses the function
    # execution role; see ADR-004/ADR-006 and Lambda's DynamoDB Streams error
    # handling docs. Only failed/exhausted stream records go to this queue.
    sid       = "SendToNotificationDlq"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.notification_dlq.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.notify_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "notify" {
  role   = aws_iam_role.notify.id
  policy = data.aws_iam_policy_document.notify.json
}

# ---- inventory: read-only inventory API, write own logs & X-Ray ----

resource "aws_iam_role" "inventory" {
  name               = "${var.project_name}-${var.environment}-inventory"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "inventory" {
  statement {
    sid = "ReadInventoryTable"
    actions = [
      "dynamodb:Query",
      "dynamodb:GetItem",
    ]
    resources = [aws_dynamodb_table.inventory.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.inventory_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "inventory" {
  role   = aws_iam_role.inventory.id
  policy = data.aws_iam_policy_document.inventory.json
}

# ---- inventory_admin: trusted direct-only inventory creation, write own
# logs & X-Ray. No API Gateway invoke permission and no API route exist for
# this function. ----

resource "aws_iam_role" "inventory_admin" {
  name               = "${var.project_name}-${var.environment}-inventory-admin"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "inventory_admin" {
  statement {
    sid       = "CreateInventoryRows"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.inventory.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.inventory_admin_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "inventory_admin" {
  role   = aws_iam_role.inventory_admin.id
  policy = data.aws_iam_policy_document.inventory_admin.json
}

# ---- place_order: transactional order/idempotency/outbox writes, duplicate
# status reads, inventory price guards, idempotency reads, own logs & X-Ray ----

resource "aws_iam_role" "place_order" {
  name               = "${var.project_name}-${var.environment}-place-order"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "place_order" {
  statement {
    sid       = "ReadWriteOrdersTable"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.orders.arn]
  }
  statement {
    sid       = "ReadWriteIdempotencyTable"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem"]
    resources = [aws_dynamodb_table.idempotency.arn]
  }
  statement {
    sid       = "ReadAndGuardInventoryTable"
    actions   = ["dynamodb:GetItem", "dynamodb:ConditionCheckItem"]
    resources = [aws_dynamodb_table.inventory.arn]
  }
  statement {
    sid       = "WriteOutboxTable"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.outbox.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.place_order_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "place_order" {
  role   = aws_iam_role.place_order.id
  policy = data.aws_iam_policy_document.place_order.json
}

# ---- outbox_publisher: read outbox stream/table, send to orders queue,
# write own logs & X-Ray, send failed records to the on-failure DLQ ----

resource "aws_iam_role" "outbox_publisher" {
  name               = "${var.project_name}-${var.environment}-outbox-publisher"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "outbox_publisher" {
  statement {
    sid       = "ReadWriteOutboxTable"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.outbox.arn]
  }
  statement {
    sid = "ReadOutboxStream"
    actions = [
      "dynamodb:DescribeStream",
      "dynamodb:GetRecords",
      "dynamodb:GetShardIterator",
      "dynamodb:ListStreams",
    ]
    resources = ["${aws_dynamodb_table.outbox.arn}/stream/*"]
  }
  statement {
    sid       = "SendToOrdersQueue"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.orders_queue.arn]
  }
  statement {
    # Event source mapping on-failure destination delivery uses the
    # function execution role; see ADR-004 and Lambda's DynamoDB error docs.
    sid       = "SendToOnFailureDestination"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.outbox_publisher_dlq.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.outbox_publisher_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "outbox_publisher" {
  role   = aws_iam_role.outbox_publisher.id
  policy = data.aws_iam_policy_document.outbox_publisher.json
}

# ---- order_status: read-only order status lookup, own logs & X-Ray ----

resource "aws_iam_role" "order_status" {
  name               = "${var.project_name}-${var.environment}-order-status"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  tags               = var.tags
}

data "aws_iam_policy_document" "order_status" {
  statement {
    sid       = "ReadOrdersTable"
    actions   = ["dynamodb:GetItem"]
    resources = [aws_dynamodb_table.orders.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.order_status_function_name}:*"]
  }
  statement {
    sid       = "WriteXRayTraces"
    actions   = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "order_status" {
  role   = aws_iam_role.order_status.id
  policy = data.aws_iam_policy_document.order_status.json
}
