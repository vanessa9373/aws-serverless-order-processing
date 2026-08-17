"""DynamoDB Streams-triggered handler: publishes an SNS notification for
every new order confirmed (INSERT event). Ignores MODIFY/REMOVE events —
this pipeline never updates or deletes order records, but the check is
explicit rather than assumed.
"""
from __future__ import annotations

import json
import logging

import boto3

from common.config import aws_region, order_notifications_topic_arn
from common.logging_utils import get_logger, log_with_context

logger = get_logger(__name__)


def _sns_client():
    return boto3.client("sns", region_name=aws_region())


def _deserialize_stream_image(image: dict) -> dict:
    """Converts a DynamoDB Streams NewImage (typed AttributeValue map) into
    a plain dict. Handles only the types this pipeline's order records
    actually use (S, N, L, M) — not a general-purpose deserializer."""
    result = {}
    for key, typed_value in image.items():
        if "S" in typed_value:
            result[key] = typed_value["S"]
        elif "N" in typed_value:
            result[key] = float(typed_value["N"])
        elif "L" in typed_value:
            result[key] = [
                _deserialize_stream_image(v.get("M", {})) if "M" in v else v for v in typed_value["L"]
            ]
        elif "M" in typed_value:
            result[key] = _deserialize_stream_image(typed_value["M"])
    return result


def lambda_handler(event: dict, context: object) -> dict:
    sns = _sns_client()
    published = 0

    for record in event.get("Records", []):
        if record.get("eventName") != "INSERT":
            continue

        new_image = record.get("dynamodb", {}).get("NewImage", {})
        order = _deserialize_stream_image(new_image)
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
        published += 1
        log_with_context(
            logger,
            logging.INFO,
            "Order confirmation notification published",
            correlation_id=correlation_id,
            order_id=order_id,
        )

    return {"notificationsPublished": published}
