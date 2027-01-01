"""Resource configuration, read from environment variables (set by
Terraform outputs in a real deployment, set by test fixtures locally).
No values here are secrets — queue URLs/table names/topic ARNs are not
sensitive.

Read lazily via functions, not module-level constants: tests create
mocked SQS/DynamoDB/SNS resources per-test (moto assigns URLs/ARNs that
don't exist until the mock is active) and set the matching env var
right before invoking a handler. Module-level constants would freeze the
empty default at import time, before any test fixture runs.
"""
from __future__ import annotations

import os


def aws_region() -> str:
    return os.environ.get("AWS_REGION", "us-east-1")


def order_queue_url() -> str:
    return os.environ["ORDER_QUEUE_URL"]


def orders_table_name() -> str:
    return os.environ.get("ORDERS_TABLE_NAME", "orders")


def inventory_table_name() -> str:
    return os.environ.get("INVENTORY_TABLE_NAME", "inventory")


def idempotency_table_name() -> str:
    return os.environ.get("IDEMPOTENCY_TABLE_NAME", "idempotency")


def outbox_table_name() -> str:
    return os.environ.get("OUTBOX_TABLE_NAME", "outbox")


def order_notifications_topic_arn() -> str:
    return os.environ["ORDER_NOTIFICATIONS_TOPIC_ARN"]


def environment_name() -> str:
    return os.environ.get("ENVIRONMENT", "dev")


def metrics_namespace() -> str:
    return os.environ.get("METRICS_NAMESPACE", "FlashRush/Business")
