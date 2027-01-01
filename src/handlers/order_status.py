"""API Gateway handler: ``GET /orders/{order_id}``.

Returns an allowlisted, owner-only customer-facing view of one order's
current status using a strongly consistent DynamoDB ``GetItem``. The caller
must present a verified API Gateway JWT authorizer subject matching the
order's stored ``owner_subject``; both unknown and non-owned orders return the
same ``404`` response. Internal-only order fields (customer_id,
owner_subject, correlation_id, idempotency_key, request_hash, outbox
payloads, and storage details) and AWS error details are never returned.
"""
from __future__ import annotations

import json
import logging
import re
from decimal import Decimal
from urllib.parse import unquote

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from common.auth import (
    AuthenticationError,
    extract_verified_subject,
    normalize_verified_subject,
)
from common.config import aws_region, orders_table_name
from common.logging_utils import (
    get_logger,
    log_with_context,
    new_correlation_id,
    normalize_correlation_id,
)
from common.schema import ValidationError

logger = get_logger(__name__)

MAX_ORDER_ID_BYTES = 2048

STATUS_QUEUED = "queued"
STATUS_CONFIRMED = "confirmed"
STATUS_REJECTED_OUT_OF_STOCK = "rejected_out_of_stock"
STATUS_REJECTED_PRICE_CHANGED = "rejected_price_changed"
SUPPORTED_STATUSES = frozenset(
    {
        STATUS_QUEUED,
        STATUS_CONFIRMED,
        STATUS_REJECTED_OUT_OF_STOCK,
        STATUS_REJECTED_PRICE_CHANGED,
    }
)
SUPPORTED_FAILURE_REASONS = frozenset({"out_of_stock", "price_changed"})
_TIMESTAMP_FIELDS = ("created_at", "updated_at", "confirmed_at", "rejected_at")
_ORDER_STATUS_PATH = re.compile(r"^/orders/([^/]+)/?$")


class MalformedStoredOrderError(Exception):
    """Raised when an orders-table item cannot be safely exposed."""


def _table():
    return boto3.resource("dynamodb", region_name=aws_region()).Table(orders_table_name())


def _response(
    status_code: int,
    body: dict,
    extra_headers: dict[str, str] | None = None,
) -> dict:
    headers = {
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
    }
    if extra_headers:
        headers.update(extra_headers)
    return {
        "statusCode": status_code,
        "headers": headers,
        "body": json.dumps(body, allow_nan=False),
    }


def _headers(event: dict) -> dict[str, str]:
    normalized: dict[str, str] = {}
    raw_headers = event.get("headers")
    if isinstance(raw_headers, dict):
        for name, value in raw_headers.items():
            if isinstance(name, str) and value is not None:
                normalized.setdefault(name.lower(), str(value))
    return normalized


def _extract_correlation_id(event: dict) -> str:
    candidate = normalize_correlation_id(_headers(event).get("x-correlation-id"))
    return candidate or new_correlation_id()


def _http_method(event: dict) -> str | None:
    request_context = event.get("requestContext")
    if isinstance(request_context, dict):
        http = request_context.get("http")
        if isinstance(http, dict) and http.get("method"):
            return str(http["method"]).upper()
    if event.get("httpMethod"):
        return str(event["httpMethod"]).upper()
    return None


def validate_order_id(order_id: object) -> str:
    if not isinstance(order_id, str) or not order_id.strip():
        raise ValidationError(["order_id is required and must be a non-empty string"])
    normalized = order_id.strip()
    if len(normalized.encode("utf-8")) > MAX_ORDER_ID_BYTES:
        raise ValidationError([f"order_id must be at most {MAX_ORDER_ID_BYTES} UTF-8 bytes"])
    if "/" in normalized or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in normalized):
        raise ValidationError(["order_id is not a valid identifier"])
    return normalized


def _extract_order_id(event: dict) -> str:
    path_params = event.get("pathParameters")
    if isinstance(path_params, dict) and "order_id" in path_params:
        # API Gateway HTTP API v2 pathParameters are already URL-decoded.
        return validate_order_id(path_params.get("order_id"))

    raw_path = event.get("rawPath") or event.get("path")
    if isinstance(raw_path, str):
        match = _ORDER_STATUS_PATH.match(raw_path)
        if match:
            return validate_order_id(unquote(match.group(1)))
    return validate_order_id(None)


def _get_order_item(order_id: str) -> dict | None:
    response = _table().get_item(
        Key={"order_id": order_id},
        ConsistentRead=True,
    )
    if not isinstance(response, dict):
        raise MalformedStoredOrderError("DynamoDB returned a non-object response")
    item = response.get("Item")
    if item is None:
        return None
    if not isinstance(item, dict):
        raise MalformedStoredOrderError("stored order item is not an object")
    return item


def _format_timestamp(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise MalformedStoredOrderError(f"stored {field} is not a numeric timestamp")
    if isinstance(value, Decimal):
        if not value.is_finite() or value != value.to_integral_value():
            raise MalformedStoredOrderError(f"stored {field} is not an integer timestamp")
        timestamp = int(value)
    else:
        timestamp = value
    if timestamp < 0:
        raise MalformedStoredOrderError(f"stored {field} is negative")
    return timestamp


def _format_order_status(requested_order_id: str, item: dict) -> dict:
    stored_order_id = item.get("order_id")
    if not isinstance(stored_order_id, str) or stored_order_id != requested_order_id:
        raise MalformedStoredOrderError("stored order_id is missing or does not match key")

    status = item.get("status")
    if not isinstance(status, str) or status not in SUPPORTED_STATUSES:
        raise MalformedStoredOrderError("stored order status is missing or unsupported")

    body: dict = {
        "order_id": stored_order_id,
        "status": status,
    }

    if "sale_id" in item:
        sale_id = item["sale_id"]
        if not isinstance(sale_id, str) or not sale_id.strip():
            raise MalformedStoredOrderError("stored sale_id is invalid")
        body["sale_id"] = sale_id

    for field in _TIMESTAMP_FIELDS:
        if field in item:
            body[field] = _format_timestamp(item[field], field)

    if "failure_reason" in item:
        failure_reason = item["failure_reason"]
        if not isinstance(failure_reason, str) or failure_reason not in SUPPORTED_FAILURE_REASONS:
            raise MalformedStoredOrderError("stored failure_reason is invalid")
        body["failure_reason"] = failure_reason

    return body


def get_order_status(order_id: object, owner_subject: object) -> dict | None:
    """Return the allowlisted status view for a caller-owned order.

    Returns ``None`` for an unknown order, an order owned by a different
    verified subject, or a legacy/unowned order lacking ``owner_subject``.
    All three cases are indistinguishable to callers.
    """
    normalized_order_id = validate_order_id(order_id)
    verified_owner = normalize_verified_subject(owner_subject)
    item = _get_order_item(normalized_order_id)
    if item is None:
        return None
    stored_owner = item.get("owner_subject")
    if not isinstance(stored_owner, str) or stored_owner != verified_owner:
        return None
    return _format_order_status(normalized_order_id, item)


def lambda_handler(event: dict, context: object = None) -> dict:
    if not isinstance(event, dict):
        return _response(400, {"errors": ["request must be a JSON object"]})

    correlation_id = _extract_correlation_id(event)
    try:
        owner_subject = extract_verified_subject(event)
    except AuthenticationError:
        log_with_context(
            logger,
            logging.WARNING,
            "Order status request was not authenticated",
            correlation_id=correlation_id,
        )
        return _response(401, {"error": "unauthorized"})

    method = _http_method(event)
    if method is not None and method != "GET":
        return _response(405, {"error": "method_not_allowed"}, {"Allow": "GET"})

    order_id = "unknown"
    try:
        order_id = _extract_order_id(event)
        response_body = get_order_status(order_id, owner_subject)
    except ValidationError as exc:
        log_with_context(
            logger,
            logging.WARNING,
            "Order status request failed validation",
            correlation_id=correlation_id,
        )
        return _response(400, {"errors": exc.errors})
    except MalformedStoredOrderError:
        log_with_context(
            logger,
            logging.ERROR,
            "Stored order record is malformed",
            correlation_id=correlation_id,
            order_id=order_id,
        )
        return _response(500, {"error": "internal_error"})
    except (ClientError, BotoCoreError):
        log_with_context(
            logger,
            logging.ERROR,
            "DynamoDB GetItem failed while reading order status",
            correlation_id=correlation_id,
            order_id=order_id,
        )
        return _response(503, {"error": "service_unavailable"})
    except Exception:
        logger.exception(
            "Unexpected error serving order status",
            extra={"correlation_id": correlation_id, "order_id": order_id},
        )
        return _response(500, {"error": "internal_error"})

    if response_body is None:
        log_with_context(
            logger,
            logging.INFO,
            "Order status lookup found no caller-owned order",
            correlation_id=correlation_id,
            order_id=order_id,
        )
        return _response(404, {"error": "order_not_found"})

    return _response(200, response_body)
