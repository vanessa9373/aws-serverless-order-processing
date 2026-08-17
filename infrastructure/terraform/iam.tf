# Three roles, one per Lambda, each scoped to exactly the resources that
# function touches — not a shared "lambda-execution-role" with the union
# of every permission any function needs.

data "aws_caller_identity" "current" {}

locals {
  log_group_arn_prefix = "arn:aws:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group"

  # Defined once here (not read off the aws_lambda_function resources) so
  # each role's policy doesn't create a circular dependency: the Lambda
  # needs the role to exist first, so the role's policy can't depend on
  # the Lambda's computed attributes.
  validate_order_function_name = "${var.project_name}-${var.environment}-validate-order"
  process_order_function_name  = "${var.project_name}-${var.environment}-process-order"
  notify_function_name         = "${var.project_name}-${var.environment}-notify"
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
}

resource "aws_iam_role_policy" "validate_order" {
  role   = aws_iam_role.validate_order.id
  policy = data.aws_iam_policy_document.validate_order.json
}

# ---- process_order: read/delete from SQS, write to DynamoDB ----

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
    sid       = "WriteOrdersTable"
    actions   = ["dynamodb:PutItem"]
    resources = [aws_dynamodb_table.orders.arn]
  }
  statement {
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.process_order_function_name}:*"]
  }
}

resource "aws_iam_role_policy" "process_order" {
  role   = aws_iam_role.process_order.id
  policy = data.aws_iam_policy_document.process_order.json
}

# ---- notify: read DynamoDB Streams, publish to SNS ----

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
    sid       = "WriteOwnLogs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${local.log_group_arn_prefix}:/aws/lambda/${local.notify_function_name}:*"]
  }
}

resource "aws_iam_role_policy" "notify" {
  role   = aws_iam_role.notify.id
  policy = data.aws_iam_policy_document.notify.json
}
