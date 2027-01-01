"""Static Terraform assertions for Phase 8.2 operational alert separation and
notification failure handling.

These complement `terraform validate`/Checkov by pinning:
- a dedicated order-operations-alerts SNS topic for all CloudWatch alarms;
- customer notifications remaining on the separate order_notifications topic;
- an optional, manually confirmed operations email subscription;
- a standard encrypted notification DLQ with least-privilege access;
- DynamoDB Streams partial-batch failure reporting, retry limits, and the
  on-failure destination on the notify event source mapping.
"""
from __future__ import annotations

import re
from pathlib import Path

TERRAFORM_DIR = Path(__file__).resolve().parents[2] / "infrastructure" / "terraform"

EXPECTED_ALARMS = {
    "dlq_not_empty",
    "process_order_errors",
    "validate_order_4xx",
    "outbox_publisher_errors",
    "outbox_publisher_throttles",
    "outbox_publisher_iterator_age",
    "outbox_publisher_dlq_not_empty",
    "notify_errors",
    "notify_iterator_age",
    "notification_dlq_not_empty",
    "api_gateway_5xx",
    "process_order_throttles",
    "orders_queue_oldest_message_age",
    "orders_table_throttles",
}


def _read(name: str) -> str:
    return (TERRAFORM_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _blocks(text: str, kind: str) -> dict[tuple[str, str], str]:
    pattern = re.compile(
        rf'{kind}\s+"([^"]+)"\s+"([^"]+)"\s*\{{(.*?)\n\}}',
        re.DOTALL,
    )
    return {(resource_type, name): body for resource_type, name, body in pattern.findall(text)}


def test_operational_alerts_topic_is_separate_from_customer_notifications():
    sns = _read("sns.tf")
    resources = _blocks(sns, "resource")

    notifications = resources[("aws_sns_topic", "order_notifications")]
    alerts = resources[("aws_sns_topic", "order_operations_alerts")]
    assert "-order-notifications" in notifications
    assert "-order-operations-alerts" in alerts
    assert 'kms_master_key_id = "alias/aws/sns"' in notifications
    assert 'kms_master_key_id = "alias/aws/sns"' in alerts
    assert "tags = var.tags" in notifications
    assert "tags = var.tags" in alerts


def test_ops_email_subscription_is_optional_and_attached_only_to_alerts_topic():
    sns = _read("sns.tf")
    subscription = _blocks(sns, "resource")[("aws_sns_topic_subscription", "ops_email")]

    assert 'count = trimspace(var.alarm_notification_email) != "" ? 1 : 0' in subscription
    assert "topic_arn = aws_sns_topic.order_operations_alerts.arn" in subscription
    assert "order_notifications" not in subscription
    assert 'protocol  = "email"' in subscription
    assert "endpoint  = trimspace(var.alarm_notification_email)" in subscription

    variables = _read("variables.tf")
    variable_block = re.search(
        r'variable "alarm_notification_email" \{(.*?)\n\}', variables, re.DOTALL
    ).group(1)
    assert "manual confirmation" in variable_block.lower()
    assert "no email recipient" in variable_block.lower()
    assert 'default     = ""' in variable_block


def test_all_cloudwatch_alarms_publish_only_to_operational_alerts_topic():
    cloudwatch = _read("cloudwatch.tf")
    assert "order_notifications" not in cloudwatch

    alarms = {
        name: body
        for (resource_type, name), body in _blocks(cloudwatch, "resource").items()
        if resource_type == "aws_cloudwatch_metric_alarm"
    }
    assert set(alarms) == EXPECTED_ALARMS
    for name, body in alarms.items():
        assert "alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]" in body, name
        assert "aws_sns_topic.order_notifications" not in body, name

    for required in ("notify_errors", "notify_iterator_age", "notification_dlq_not_empty"):
        assert required in alarms


def test_operational_alarm_descriptions_contain_no_customer_pii():
    cloudwatch = _read("cloudwatch.tf")
    for forbidden in (
        "customer",
        "email",
        "phone",
        "address",
        "PII",
    ):
        assert forbidden not in cloudwatch


def test_notification_dlq_is_standard_encrypted_retained_and_tagged():
    sqs = _read("sqs.tf")
    dlq = _blocks(sqs, "resource")[("aws_sqs_queue", "notification_dlq")]

    assert 'name                      = "${var.project_name}-${var.environment}-notification-dlq"' in dlq
    assert "sqs_managed_sse_enabled   = true" in dlq
    assert "message_retention_seconds = 1209600" in dlq
    assert "tags                      = var.tags" in dlq
    assert "fifo_queue" not in dlq


def test_notify_iam_publishes_only_to_customer_topic_and_sends_failures_to_dlq():
    iam = _read("iam.tf")
    notify_policy = _blocks(iam, "data")[("aws_iam_policy_document", "notify")]

    assert '"sns:Publish"' in notify_policy
    assert "resources = [aws_sns_topic.order_notifications.arn]" in notify_policy
    assert '"sqs:SendMessage"' in notify_policy
    assert "resources = [aws_sqs_queue.notification_dlq.arn]" in notify_policy
    assert "order_operations_alerts" not in notify_policy
    for forbidden in (
        "sqs:ReceiveMessage",
        "sqs:DeleteMessage",
        "sqs:GetQueueAttributes",
        "aws_sqs_queue.orders_queue.arn",
        "sns:Publish\"\n    resources = [aws_sns_topic.order_operations_alerts.arn]",
    ):
        assert forbidden not in notify_policy


def test_notify_event_source_mapping_reports_failures_retries_and_dead_letters():
    lambda_tf = _read("lambda.tf")
    mapping = _blocks(lambda_tf, "resource")[
        ("aws_lambda_event_source_mapping", "notify_from_dynamodb_streams")
    ]

    assert "event_source_arn               = aws_dynamodb_table.orders.stream_arn" in mapping
    assert "function_name                  = aws_lambda_function.notify.arn" in mapping
    assert 'starting_position              = "LATEST"' in mapping
    assert "batch_size                     = 10" in mapping
    assert 'function_response_types        = ["ReportBatchItemFailures"]' in mapping
    assert "maximum_retry_attempts         = 5" in mapping
    assert "maximum_record_age_in_seconds  = 3600" in mapping
    assert "bisect_batch_on_function_error = true" in mapping
    assert "destination_config" in mapping
    assert "destination_arn = aws_sqs_queue.notification_dlq.arn" in mapping
