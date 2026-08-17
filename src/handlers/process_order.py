"""SQS-triggered handler: writes each order to DynamoDB idempotently.

Uses Lambda's partial-batch-failure reporting (`batchItemFailures`) so one
bad message in a batch doesn't force SQS to redeliver messages that
actually succeeded — only the failed `messageId`s go back on the queue
(and eventually to the DLQ once the queue's `maxReceiveCount` is
exceeded, which is configured in Terraform, not reimplemented here).
"""
from __future__ import annotations

import json
import logging
import time
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from common.config import aws_region, orders_table_name
from common.logging_utils import get_logger, log_with_context
from common.schema import FORCED_FAILURE_SKU

logger = get_logger(__name__)


class ProcessingFailure(Exception):
    """Raised for a processing error that should be retried by SQS."""


def _table():
    return boto3.resource("dynamodb", region_name=aws_region()).Table(orders_table_name())


def _floats_to_decimal(value):
    """DynamoDB's boto3 resource API rejects native `float` outright (it
    raises rather than silently losing precision) — everything numeric
    has to be `Decimal`. Converting via `str()` avoids introducing binary
    floating-point error in the conversion itself."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, list):
        return [_floats_to_decimal(v) for v in value]
    if isinstance(value, dict):
        return {k: _floats_to_decimal(v) for k, v in value.items()}
    return value


def process_single_order(message_body: dict) -> str:
    """Returns 'created', 'duplicate', or raises ProcessingFailure.

    Idempotency: the DynamoDB conditional write is the source of truth —
    a duplicate `order_id` never creates a second item, regardless of how
    many times SQS redelivers the message (at-least-once delivery is a
    given with SQS; this is what makes at-least-once safe to treat as
    effectively-once for the order record itself).
    """
    order_id = message_body["order_id"]
    correlation_id = message_body.get("correlation_id", "unknown")

    for item in message_body.get("items", []):
        if item.get("sku") == FORCED_FAILURE_SKU:
            log_with_context(
                logger,
                logging.ERROR,
                "Processing failed (forced-failure test SKU present)",
                correlation_id=correlation_id,
                order_id=order_id,
            )
            raise ProcessingFailure(f"Simulated processing failure for order {order_id}")

    table = _table()
    try:
        table.put_item(
            Item={
                "order_id": order_id,
                "customer_id": message_body["customer_id"],
                "items": _floats_to_decimal(message_body["items"]),
                "total": _floats_to_decimal(message_body["total"]),
                "correlation_id": correlation_id,
                "status": "confirmed",
                "created_at": int(time.time()),
            },
            ConditionExpression="attribute_not_exists(order_id)",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            log_with_context(
                logger,
                logging.INFO,
                "Duplicate order detected, skipping (idempotent no-op)",
                correlation_id=correlation_id,
                order_id=order_id,
            )
            return "duplicate"
        raise

    log_with_context(
        logger,
        logging.INFO,
        "Order written to DynamoDB",
        correlation_id=correlation_id,
        order_id=order_id,
    )
    return "created"


def lambda_handler(event: dict, context: object) -> dict:
    batch_item_failures = []

    for record in event.get("Records", []):
        message_id = record["messageId"]
        try:
            message_body = json.loads(record["body"])
            process_single_order(message_body)
        except ProcessingFailure:
            batch_item_failures.append({"itemIdentifier": message_id})
        except Exception:
            logger.exception("Unexpected error processing record %s", message_id)
            batch_item_failures.append({"itemIdentifier": message_id})

    return {"batchItemFailures": batch_item_failures}
