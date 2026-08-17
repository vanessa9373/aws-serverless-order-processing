resource "aws_sns_topic" "order_notifications" {
  name              = "${var.project_name}-${var.environment}-order-notifications"
  kms_master_key_id = "alias/aws/sns" # AWS-managed key — no custom KMS key to provision/pay for at this scale

  tags = var.tags
}

resource "aws_sns_topic_subscription" "ops_email" {
  count = var.alarm_notification_email != "" ? 1 : 0

  topic_arn = aws_sns_topic.order_notifications.arn
  protocol  = "email"
  endpoint  = var.alarm_notification_email
}
