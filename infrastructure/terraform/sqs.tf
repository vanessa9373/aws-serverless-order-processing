resource "aws_sqs_queue" "orders_dlq" {
  name                      = "${var.project_name}-${var.environment}-orders-dlq"
  message_retention_seconds = 1209600 # 14 days — max retention, DLQ messages need investigation, not silent expiry
  sqs_managed_sse_enabled   = true
  tags                      = var.tags
}

resource "aws_sqs_queue" "outbox_publisher_dlq" {
  name                      = "${var.project_name}-${var.environment}-outbox-publisher-dlq"
  message_retention_seconds = 1209600 # 14 days — same retention policy as orders_dlq
  sqs_managed_sse_enabled   = true
  tags                      = var.tags
}

# On-failure destination for the notify DynamoDB Streams event source mapping.
# Standard queue, server-side encrypted, 14-day retention for investigation.
resource "aws_sqs_queue" "notification_dlq" {
  name                      = "${var.project_name}-${var.environment}-notification-dlq"
  message_retention_seconds = 1209600 # 14 days — same retention policy as other DLQs
  sqs_managed_sse_enabled   = true
  tags                      = var.tags
}

resource "aws_sqs_queue" "orders_queue" {
  name                       = "${var.project_name}-${var.environment}-orders-queue"
  visibility_timeout_seconds = var.sqs_visibility_timeout_seconds
  message_retention_seconds  = 345600 # 4 days
  sqs_managed_sse_enabled    = true

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.orders_dlq.arn
    maxReceiveCount     = var.sqs_max_receive_count
  })

  tags = var.tags
}

# Lets the DLQ's source be discoverable from the AWS console / `aws sqs list-dead-letter-source-queues`.
resource "aws_sqs_queue_redrive_allow_policy" "orders_dlq_allow" {
  queue_url = aws_sqs_queue.orders_dlq.id
  redrive_allow_policy = jsonencode({
    redrivePermission = "byQueue"
    sourceQueueArns   = [aws_sqs_queue.orders_queue.arn]
  })
}
