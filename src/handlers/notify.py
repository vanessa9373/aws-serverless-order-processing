"""DynamoDB Streams-triggered handler: publishes an SNS notification when an
order becomes ``confirmed``.

Publishes for legacy-style INSERT events whose status is ``confirmed`` and
for MODIFY transitions from ``queued`` to ``confirmed`` (flash orders).
Ignores REMOVE events, other MODIFY transitions, inserts with any other
status (for example initially ``queued`` or rejected flash orders), and
updates to orders that were already confirmed.

Delivery is at-least-once, never exactly-once: DynamoDB Streams can redeliver
records, Lambda retries failed batches from the first failed sequence number,
and SNS delivery is itself at-least-once, so a customer may receive duplicate
notifications. Downstream consumers should deduplicate notifications by
``order_id`` (for example by treating the first confirmed notification for an
order as authoritative and ignoring repeats) rather than assuming exactly
one notification per confirmed order.

Failure handling uses DynamoDB Streams partial batch responses. Records are
processed in order; the first failure stops the batch and returns that
record's DynamoDB ``SequenceNumber`` as
``batchItemFailures[].itemIdentifier`` so successfully published earlier
records stay checkpointed and the failed record (plus any records after it)
can retry. If a failed record has no ``SequenceNumber`` the invocation fails
rather than silently discarding the failure.
"""
from __future__ import annotations

import json
import logging

import boto3

from common.config import aws_region, order_notifications_topic_arn
from common.logging_utils import get_logger, log_with_context

logger = get_logger(__name__)


class NotificationError(Exception):
    """Raised for malformed stream events that cannot be safely checkpointed."""


def _sns_client():
    return boto3.client("sns", region_name=aws_region())


def _deserialize_attribute_value(typed_value: object):
    if not isinstance(typed_value, dict) or not typed_value:
        raise NotificationError("Malformed DynamoDB stream attribute")
    if "S" in typed_value:
        value = typed_value["S"]
        if not isinstance(value, str):
            raise NotificationError("Malformed DynamoDB stream string attribute")
        return value
    if "N" in typed_value:
        try:
            return float(typed_value["N"])
        except (TypeError, ValueError) as exc:
            raise NotificationError("Malformed DynamoDB stream number attribute") from exc
    if "L" in typed_value:
        values = typed_value["L"]
        if not isinstance(values, list):
            raise NotificationError("Malformed DynamoDB stream list attribute")
        return [_deserialize_attribute_value(value) for value in values]
    if "M" in typed_value:
        return _deserialize_stream_image(typed_value["M"])
    if "BOOL" in typed_value:
        return bool(typed_value["BOOL"])
    if "NULL" in typed_value:
        return None
    raise NotificationError("Unsupported DynamoDB stream attribute type")


def _deserialize_stream_image(image: object) -> dict:
    """Converts a DynamoDB Streams image (typed AttributeValue map) into a
    plain dict. Supports the scalar/list/map types used by order records
    (S, N, L, M, plus BOOL/NULL) and raises ``NotificationError`` for
    malformed or unsupported values rather than silently dropping data."""
    if not isinstance(image, dict):
        raise NotificationError("DynamoDB stream image must be an object")
    result = {}
    for key, typed_value in image.items():
        if not isinstance(key, str):
            raise NotificationError("DynamoDB stream attribute name must be a string")
        result[key] = _deserialize_attribute_value(typed_value)
    return result


def _extract_sequence_number(record: dict) -> str | None:
    dynamodb = record.get("dynamodb")
    if isinstance(dynamodb, dict):
        sequence_number = dynamodb.get("SequenceNumber")
        if isinstance(sequence_number, str) and sequence_number:
            return sequence_number
    sequence_number = record.get("SequenceNumber")
    if isinstance(sequence_number, str) and sequence_number:
        return sequence_number
    return None


def _status_from_image(image: dict) -> object:
    typed_status = image.get("status")
    if typed_status is None:
        return None
    return _deserialize_attribute_value(typed_status)


def _confirmed_order(record: dict) -> dict | None:
    """Return the deserialized order if this record warrants a notification.

    Irrelevant events/transitions return ``None`` without fully deserializing
    their images (so irrelevant records with unrelated unsupported attributes
    are still ignored). Malformed relevant records that cannot be evaluated
    raise ``NotificationError`` so they are retried and eventually
    dead-lettered instead of being silently ignored.
    """
    event_name = record.get("eventName")
    if event_name not in ("INSERT", "MODIFY"):
        return None

    dynamodb = record.get("dynamodb")
    if not isinstance(dynamodb, dict):
        raise NotificationError("DynamoDB stream record is missing its dynamodb payload")
    new_image = dynamodb.get("NewImage")
    if not isinstance(new_image, dict):
        raise NotificationError("DynamoDB stream record is missing NewImage")
    new_status = _status_from_image(new_image)

    if event_name == "INSERT":
        if new_status != "confirmed":
            return None
        return _deserialize_stream_image(new_image)

    old_image = dynamodb.get("OldImage")
    if old_image is None:
        # A MODIFY without an OldImage cannot be shown to be the flash
        # queued -> confirmed transition, so it is not a notification.
        return None
    if not isinstance(old_image, dict):
        raise NotificationError("DynamoDB stream OldImage must be an object")
    if _status_from_image(old_image) != "queued" or new_status != "confirmed":
        return None
    return _deserialize_stream_image(new_image)


def _publish_confirmation(sns, order: dict) -> None:
    order_id = order.get("order_id", "unknown")
    correlation_id = order.get("correlation_id", "unknown")
    message = {
        "order_id": order_id,
        "customer_id": order.get("customer_id"),
        "total": order.get("total"),
        "status": order.get("status"),
    }
    sns.publish(
        TopicArn=order_notifications_topic_arn(),
        Message=json.dumps(message),
        Subject=f"Order confirmed: {order_id}",
        MessageAttributes={
            "correlation_id": {"DataType": "String", "StringValue": correlation_id},
        },
    )


def lambda_handler(event: dict, context: object = None) -> dict:
    """Process DynamoDB Stream records in order with partial-batch failures.

    Successful notifications are preserved; the first failed record stops the
    batch and reports its DynamoDB ``SequenceNumber`` (never ``eventID``) as
    the checkpoint. The local harness and tests mirror Lambda's behavior by
    retrying from that checkpoint.
    """
    if not isinstance(event, dict):
        raise NotificationError("Stream event must be a JSON object")
    records = event.get("Records")
    if not isinstance(records, list):
        raise NotificationError("Stream event is missing a Records list")

    sns = None
    batch_item_failures: list[dict[str, str]] = []

    for record in records:
        if not isinstance(record, dict):
            raise NotificationError("Stream record must be a JSON object")

        sequence_number = _extract_sequence_number(record)
        order = None
        try:
            order = _confirmed_order(record)
            if order is None:
                continue
            if sns is None:
                sns = _sns_client()
            _publish_confirmation(sns, order)
        except Exception:
            failure_context = {}
            if isinstance(order, dict):
                for key in ("order_id", "correlation_id"):
                    value = order.get(key)
                    if isinstance(value, str) and value:
                        failure_context[key] = value
            if sequence_number is None:
                logger.exception(
                    "Notification stream record failed and has no SequenceNumber; "
                    "failing invocation",
                    extra=failure_context,
                )
                raise
            logger.exception(
                "Notification stream record failed; returning SequenceNumber %s "
                "as batch checkpoint",
                sequence_number,
                extra=failure_context,
            )
            batch_item_failures.append({"itemIdentifier": sequence_number})
            break

        log_with_context(
            logger,
            logging.INFO,
            "Order confirmation notification published",
            correlation_id=str(order.get("correlation_id", "unknown")),
            order_id=str(order.get("order_id", "unknown")),
        )

    return {"batchItemFailures": batch_item_failures}
