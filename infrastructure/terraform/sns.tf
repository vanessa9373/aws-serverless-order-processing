resource "aws_sns_topic" "order_notifications" {
  name              = "${var.project_name}-${var.environment}-order-notifications"
  kms_master_key_id = "alias/aws/sns" # AWS-managed key — no custom KMS key to provision/pay for at this scale

  tags = var.tags
}

# Operational alarms are isolated from the customer notification topic so
# alarm traffic never reaches customer notification subscribers and customer
# notifications never reach the operations alerts channel. Operational alarm
# messages contain only CloudWatch resource/metric metadata — no customer PII.
resource "aws_sns_topic" "order_operations_alerts" {
  name              = "${var.project_name}-${var.environment}-order-operations-alerts"
  kms_master_key_id = "alias/aws/sns" # AWS-managed key — same encryption posture as customer notifications

  tags = var.tags
}

# Optional operations email subscription. When alarm_notification_email is
# empty (the default) no subscription is created: alarms still publish to the
# SNS topic, but no email is delivered. AWS email subscriptions require manual
# confirmation via the email AWS sends before any alert reaches the mailbox.
resource "aws_sns_topic_subscription" "ops_email" {
  count = trimspace(var.alarm_notification_email) != "" ? 1 : 0

  topic_arn = aws_sns_topic.order_operations_alerts.arn
  protocol  = "email"
  endpoint  = trimspace(var.alarm_notification_email)
}
