"""API Gateway handler: validates an incoming order and enqueues it for
processing. Runs synchronously in the request path (fast — schema
validation only, no DB/network call beyond the SQS send), so the caller
gets an immediate, honest 202/400 rather than a black hole.
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import asdict

import boto3

from common.config import aws_region, order_queue_url
from common.logging_utils import (
    get_logger,
    log_with_context,
    new_correlation_id,
    normalize_correlation_id,
)
from common.schema import ValidationError, validate_order

logger = get_logger(__name__)


def _sqs_client():
    return boto3.client("sqs", region_name=aws_region())


def _response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def lambda_handler(event: dict, context: object) -> dict:
    headers = event.get("headers")
    raw_correlation_id = headers.get("x-correlation-id") if isinstance(headers, dict) else None
    correlation_id = normalize_correlation_id(raw_correlation_id) or new_correlation_id()

    try:
        payload = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        log_with_context(logger, logging.WARNING, "Malformed JSON body", correlation_id=correlation_id)
        errors = ["Request body is not valid JSON"]
        return _response(400, {"correlation_id": correlation_id, "errors": errors})

    try:
        order = validate_order(payload)
    except ValidationError as exc:
        log_with_context(
            logger,
            logging.WARNING,
            "Order failed validation",
            correlation_id=correlation_id,
        )
        return _response(400, {"correlation_id": correlation_id, "errors": exc.errors})

    if not order.order_id:
        order.order_id = str(uuid.uuid4())

    message_body = {
        "order_id": order.order_id,
        "customer_id": order.customer_id,
        "items": [asdict(i) for i in order.items],
        "total": order.total,
        "correlation_id": correlation_id,
    }

    sqs = _sqs_client()
    sqs.send_message(
        QueueUrl=order_queue_url(),
        MessageBody=json.dumps(message_body),
        MessageAttributes={
            "correlation_id": {"DataType": "String", "StringValue": correlation_id},
        },
    )

    log_with_context(
        logger,
        logging.INFO,
        "Order accepted and enqueued",
        correlation_id=correlation_id,
        order_id=order.order_id,
    )

    return _response(
        202, {"correlation_id": correlation_id, "order_id": order.order_id, "status": "accepted"}
    )
