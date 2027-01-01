"""SQS-triggered handler: processes legacy and flash-sale orders.

Legacy messages are written directly as ``confirmed`` orders with the
original conditional ``PutItem`` (preserving the legacy ``FORCED_FAILURE_SKU``
retry test hook). Flash-sale messages, identified by flash-only fields such
as ``sale_id``, atomically reserve inventory and transition the pre-created
``queued`` order to ``confirmed`` with a DynamoDB ``TransactWriteItems`` call.
Out-of-stock and price-change outcomes are terminal rejections recorded on
the order without changing inventory.

Uses Lambda's partial-batch-failure reporting (`batchItemFailures`) so one
bad message in a batch doesn't force SQS to redeliver messages that
actually succeeded — only the failed `messageId`s go back on the queue
(and eventually to the DLQ once the queue's `maxReceiveCount` is
exceeded, which is configured in Terraform, not reimplemented here).
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from common.config import aws_region, inventory_table_name, orders_table_name
from common.logging_utils import get_logger, log_with_context
from common.metrics import (
    METRIC_ORDER_REJECTIONS,
    METRIC_ORDERS_CONFIRMED,
    OUTCOME_OUT_OF_STOCK,
    OUTCOME_PRICE_CHANGED,
    emit_business_metric,
)
from common.pricing import calculate_line_total, calculate_order_total, round_currency, to_decimal
from common.schema import FORCED_FAILURE_SKU, MAX_ITEMS_PER_ORDER

logger = get_logger(__name__)

STATUS_QUEUED = "queued"
STATUS_CONFIRMED = "confirmed"
STATUS_REJECTED_OUT_OF_STOCK = "rejected_out_of_stock"
STATUS_REJECTED_PRICE_CHANGED = "rejected_price_changed"
FINALIZED_FLASH_STATUSES = frozenset(
    {STATUS_CONFIRMED, STATUS_REJECTED_OUT_OF_STOCK, STATUS_REJECTED_PRICE_CHANGED}
)

FAILURE_OUT_OF_STOCK = "out_of_stock"
FAILURE_PRICE_CHANGED = "price_changed"

_FLASH_TOP_LEVEL_MARKERS = frozenset({"sale_id", "request_hash", "idempotency_key"})
_FLASH_ITEM_MARKERS = frozenset({"line_total"})
_FLASH_ALLOWED_FIELDS = frozenset(
    {
        "order_id",
        "sale_id",
        "customer_id",
        "items",
        "total",
        "correlation_id",
        "request_hash",
        "idempotency_key",
    }
)
_FLASH_ITEM_ALLOWED_FIELDS = frozenset({"sku", "quantity", "unit_price", "line_total"})
_FIXED_POINT_MONEY_RE = re.compile(r"^\d+(?:\.\d{1,2})?$")


class ProcessingFailure(Exception):
    """Raised for a processing error that should be retried by SQS."""


class FlashMessageValidationError(ProcessingFailure):
    """Raised when a flash order message is malformed or incomplete."""


@dataclass(frozen=True)
class _FlashItem:
    sku: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


@dataclass(frozen=True)
class _FlashOrderMessage:
    order_id: str
    sale_id: str
    customer_id: str
    items: tuple[_FlashItem, ...]
    total: Decimal
    correlation_id: str


def _client():
    return boto3.client("dynamodb", region_name=aws_region())


def _table():
    return boto3.resource("dynamodb", region_name=aws_region()).Table(orders_table_name())


def _inventory_table():
    return boto3.resource("dynamodb", region_name=aws_region()).Table(inventory_table_name())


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


def _error_code(exc: ClientError) -> str | None:
    code = exc.response.get("Error", {}).get("Code")
    return str(code) if code is not None else None


def _is_flash_message(message_body: object) -> bool:
    """Return True for the flash outbox payload, never for legacy messages.

    The authoritative discriminator is the presence of flash-only fields
    (``sale_id``, ``request_hash``, ``idempotency_key``). Fixed-point string
    monetary values and item ``line_total`` fields are also flash-only, so a
    damaged flash message cannot silently fall back to legacy processing.
    """
    if not isinstance(message_body, dict):
        return False
    if any(field in message_body for field in _FLASH_TOP_LEVEL_MARKERS):
        return True
    if isinstance(message_body.get("total"), str):
        return True
    items = message_body.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            if any(field in item for field in _FLASH_ITEM_MARKERS):
                return True
            if isinstance(item.get("unit_price"), str):
                return True
    return False


def _require_flash_string(payload: dict, field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        raise FlashMessageValidationError(f"{field} must be a non-empty string")
    return value


def _optional_flash_string(payload: dict, field: str) -> str | None:
    if field not in payload:
        return None
    return _require_flash_string(payload, field)


def _parse_flash_money(value: object, field: str) -> Decimal:
    if isinstance(value, str):
        raw: object = value.strip()
        if not raw or not _FIXED_POINT_MONEY_RE.fullmatch(raw):
            raise FlashMessageValidationError(f"{field} must be a fixed-point decimal string")
    elif isinstance(value, Decimal):
        raw = value
    else:
        raise FlashMessageValidationError(f"{field} must be a fixed-point decimal string")

    try:
        parsed = to_decimal(raw)
        rounded = round_currency(parsed)
    except (TypeError, ValueError) as exc:
        raise FlashMessageValidationError(f"{field} must be a positive decimal value") from exc
    if parsed != rounded or parsed.as_tuple().exponent < -2:
        raise FlashMessageValidationError(f"{field} must have at most two decimal places")
    if rounded <= 0:
        raise FlashMessageValidationError(f"{field} must be a positive decimal value")
    return rounded


def _parse_flash_message(message_body: object) -> _FlashOrderMessage:
    if not isinstance(message_body, dict):
        raise FlashMessageValidationError("flash order message must be a JSON object")

    unknown_fields = sorted(set(message_body) - _FLASH_ALLOWED_FIELDS)
    if unknown_fields:
        raise FlashMessageValidationError(
            f"unsupported flash order field(s): {', '.join(unknown_fields)}"
        )

    order_id = _require_flash_string(message_body, "order_id")
    sale_id = _require_flash_string(message_body, "sale_id")
    customer_id = _require_flash_string(message_body, "customer_id")

    correlation_id_value = message_body.get("correlation_id", "unknown")
    if not isinstance(correlation_id_value, str) or not correlation_id_value.strip():
        raise FlashMessageValidationError("correlation_id must be a non-empty string")
    correlation_id = correlation_id_value

    _optional_flash_string(message_body, "request_hash")
    _optional_flash_string(message_body, "idempotency_key")

    raw_items = message_body.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise FlashMessageValidationError("items must be a non-empty list")
    if len(raw_items) > MAX_ITEMS_PER_ORDER:
        raise FlashMessageValidationError(
            f"items must contain at most {MAX_ITEMS_PER_ORDER} entries"
        )

    items: list[_FlashItem] = []
    seen_skus: set[str] = set()
    for index, raw_item in enumerate(raw_items):
        if not isinstance(raw_item, dict):
            raise FlashMessageValidationError(f"items[{index}] must be an object")
        unknown_item_fields = sorted(set(raw_item) - _FLASH_ITEM_ALLOWED_FIELDS)
        if unknown_item_fields:
            raise FlashMessageValidationError(
                f"items[{index}] has unsupported field(s): {', '.join(unknown_item_fields)}"
            )

        raw_sku = raw_item.get("sku")
        if not isinstance(raw_sku, str) or not raw_sku.strip():
            raise FlashMessageValidationError(f"items[{index}].sku must be a non-empty string")
        sku = raw_sku.strip()
        if sku in seen_skus:
            raise FlashMessageValidationError(
                f"items[{index}].sku {sku!r} is duplicated"
            )
        seen_skus.add(sku)

        quantity = raw_item.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
            raise FlashMessageValidationError(
                f"items[{index}].quantity must be a positive integer"
            )

        unit_price = _parse_flash_money(raw_item.get("unit_price"), f"items[{index}].unit_price")
        line_total = _parse_flash_money(raw_item.get("line_total"), f"items[{index}].line_total")
        expected_line_total = calculate_line_total(unit_price, quantity)
        if line_total != expected_line_total:
            raise FlashMessageValidationError(
                f"items[{index}].line_total does not match unit_price * quantity"
            )

        items.append(
            _FlashItem(
                sku=sku,
                quantity=quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
        )

    total = _parse_flash_money(message_body.get("total"), "total")
    expected_total = calculate_order_total(item.line_total for item in items)
    if total != expected_total:
        raise FlashMessageValidationError("total does not match the sum of item line totals")

    return _FlashOrderMessage(
        order_id=order_id,
        sale_id=sale_id,
        customer_id=customer_id,
        items=tuple(items),
        total=total,
        correlation_id=correlation_id,
    )


def _get_order(order_id: str, table=None) -> dict | None:
    target = table if table is not None else _table()
    response = target.get_item(Key={"order_id": order_id}, ConsistentRead=True)
    return response.get("Item")


def _get_inventory_item(sale_id: str, sku: str, table=None) -> dict | None:
    target = table if table is not None else _inventory_table()
    response = target.get_item(
        Key={"sale_id": sale_id, "sku": sku},
        ConsistentRead=True,
    )
    return response.get("Item")


def _stored_inventory_number(row: dict, field: str, sku: str) -> Decimal:
    """Return a stored numeric attribute, rejecting corrupt string values.

    DynamoDB's resource API returns ``Decimal`` for ``N`` attributes. A
    string here means the row has the wrong type (for example, ``"0"``
    instead of ``0``); that is a data-integrity/transient failure, not a
    known terminal out-of-stock or price-change outcome.
    """
    value = row.get(field)
    if isinstance(value, bool) or not isinstance(value, (Decimal, int, float)):
        raise ProcessingFailure(
            f"Inventory row for SKU {sku!r} has an invalid {field}"
        )
    try:
        return to_decimal(value)
    except (TypeError, ValueError) as exc:
        raise ProcessingFailure(
            f"Inventory row for SKU {sku!r} has an invalid {field}"
        ) from exc


def _build_flash_transaction(message: _FlashOrderMessage, now: int) -> list[dict]:
    transact_items: list[dict] = []
    for item in message.items:
        transact_items.append(
            {
                "Update": {
                    "TableName": inventory_table_name(),
                    "Key": {
                        "sale_id": {"S": message.sale_id},
                        "sku": {"S": item.sku},
                    },
                    "UpdateExpression": (
                        "SET #available = #available - :quantity, "
                        "#reserved = #reserved + :quantity, "
                        "#updated_at = :updated_at"
                    ),
                    "ConditionExpression": (
                        "attribute_exists(sale_id) AND attribute_exists(sku) AND "
                        "#available >= :quantity AND #unit_price = :expected_unit_price"
                    ),
                    "ExpressionAttributeNames": {
                        "#available": "available",
                        "#reserved": "reserved",
                        "#updated_at": "updated_at",
                        "#unit_price": "unit_price",
                    },
                    "ExpressionAttributeValues": {
                        ":quantity": {"N": str(item.quantity)},
                        ":updated_at": {"N": str(now)},
                        ":expected_unit_price": {"N": format(item.unit_price, "f")},
                    },
                }
            }
        )

    transact_items.append(
        {
            "Update": {
                "TableName": orders_table_name(),
                "Key": {"order_id": {"S": message.order_id}},
                "UpdateExpression": "SET #status = :confirmed, #updated_at = :updated_at",
                "ConditionExpression": "attribute_exists(order_id) AND #status = :queued",
                "ExpressionAttributeNames": {
                    "#status": "status",
                    "#updated_at": "updated_at",
                },
                "ExpressionAttributeValues": {
                    ":confirmed": {"S": STATUS_CONFIRMED},
                    ":queued": {"S": STATUS_QUEUED},
                    ":updated_at": {"N": str(now)},
                },
            }
        }
    )
    return transact_items


def _cancellation_reasons(exc: ClientError) -> list:
    reasons = exc.response.get("CancellationReasons")
    return reasons if isinstance(reasons, list) else []


def _classify_inventory_failure(
    message: _FlashOrderMessage,
    failed_indexes: list[int],
    inventory_table,
) -> str | None:
    """Use strongly consistent reads to attribute a condition failure.

    Returns the terminal rejection status, or ``None`` if no failing
    inventory item currently shows out-of-stock or a changed price (for
    example because a concurrent writer already restored the row), in which
    case the caller retries instead of guessing.
    """
    price_changed = False
    out_of_stock = False

    for index in failed_indexes:
        item = message.items[index]
        row = _get_inventory_item(message.sale_id, item.sku, table=inventory_table)
        if row is None:
            out_of_stock = True
            continue

        current_price = _stored_inventory_number(row, "unit_price", item.sku)
        if current_price != item.unit_price:
            price_changed = True
            continue

        available = _stored_inventory_number(row, "available", item.sku)
        if available < item.quantity:
            out_of_stock = True

    if price_changed:
        return STATUS_REJECTED_PRICE_CHANGED
    if out_of_stock:
        return STATUS_REJECTED_OUT_OF_STOCK
    return None


def _record_terminal_rejection(
    message: _FlashOrderMessage,
    status: str,
    now: int,
    orders_table,
) -> str:
    failure_reason = (
        FAILURE_PRICE_CHANGED
        if status == STATUS_REJECTED_PRICE_CHANGED
        else FAILURE_OUT_OF_STOCK
    )
    try:
        orders_table.update_item(
            Key={"order_id": message.order_id},
            UpdateExpression=(
                "SET #status = :status, #failure_reason = :failure_reason, "
                "#updated_at = :updated_at"
            ),
            ConditionExpression="attribute_exists(order_id) AND #status = :queued",
            ExpressionAttributeNames={
                "#status": "status",
                "#failure_reason": "failure_reason",
                "#updated_at": "updated_at",
            },
            ExpressionAttributeValues={
                ":status": status,
                ":failure_reason": failure_reason,
                ":queued": STATUS_QUEUED,
                ":updated_at": now,
            },
        )
    except ClientError as exc:
        if _error_code(exc) == "ConditionalCheckFailedException":
            current_order = _get_order(message.order_id, table=orders_table)
            current_status = (
                current_order.get("status") if isinstance(current_order, dict) else None
            )
            if current_status in FINALIZED_FLASH_STATUSES:
                log_with_context(
                    logger,
                    logging.INFO,
                    "Flash order already finalized concurrently; skipping rejection update",
                    correlation_id=message.correlation_id,
                    order_id=message.order_id,
                )
                return "duplicate"
            raise ProcessingFailure(
                f"Could not record rejection for flash order {message.order_id}"
            ) from exc
        log_with_context(
            logger,
            logging.ERROR,
            f"Failed to record flash order rejection: {_error_code(exc)}",
            correlation_id=message.correlation_id,
            order_id=message.order_id,
        )
        raise ProcessingFailure(
            f"Failed to record rejection for flash order {message.order_id}"
        ) from exc

    log_with_context(
        logger,
        logging.WARNING,
        f"Flash order rejected: {status}",
        correlation_id=message.correlation_id,
        order_id=message.order_id,
    )
    return status


def _process_flash_order(message_body: object) -> str:
    raw_correlation_id = (
        message_body.get("correlation_id", "unknown")
        if isinstance(message_body, dict)
        else "unknown"
    )
    correlation_id = (
        raw_correlation_id
        if isinstance(raw_correlation_id, str) and raw_correlation_id.strip()
        else "unknown"
    )
    raw_order_id = message_body.get("order_id", "unknown") if isinstance(message_body, dict) else "unknown"
    order_id = raw_order_id if isinstance(raw_order_id, str) else "unknown"

    try:
        message = _parse_flash_message(message_body)
    except FlashMessageValidationError as exc:
        log_with_context(
            logger,
            logging.WARNING,
            f"Malformed flash order message: {exc}",
            correlation_id=correlation_id,
            order_id=order_id,
        )
        raise ProcessingFailure(str(exc)) from exc

    now = int(time.time())
    transact_items = _build_flash_transaction(message, now)
    orders_table = _table()
    inventory_table = _inventory_table()

    try:
        _client().transact_write_items(TransactItems=transact_items)
    except ClientError as exc:
        error_code = _error_code(exc)
        if error_code != "TransactionCanceledException":
            log_with_context(
                logger,
                logging.ERROR,
                f"Flash order transaction failed: {error_code}",
                correlation_id=message.correlation_id,
                order_id=message.order_id,
            )
            raise ProcessingFailure(
                f"Flash order transaction failed for order {message.order_id}"
            ) from exc

        reasons = _cancellation_reasons(exc)
        for reason in reasons:
            if not isinstance(reason, dict):
                raise ProcessingFailure(
                    f"Unrecognized cancellation reason for flash order {message.order_id}"
                ) from exc
            code = reason.get("Code")
            if code not in (None, "None", "ConditionalCheckFailed"):
                log_with_context(
                    logger,
                    logging.WARNING,
                    f"Flash order transaction conflict ({code}); retrying",
                    correlation_id=message.correlation_id,
                    order_id=message.order_id,
                )
                raise ProcessingFailure(
                    f"Retryable cancellation ({code}) for flash order {message.order_id}"
                ) from exc

        failed_indexes = {
            index
            for index, reason in enumerate(reasons)
            if isinstance(reason, dict) and reason.get("Code") == "ConditionalCheckFailed"
        }
        order_index = len(message.items)

        if order_index in failed_indexes:
            current_order = _get_order(message.order_id, table=orders_table)
            current_status = (
                current_order.get("status") if isinstance(current_order, dict) else None
            )
            if current_status in FINALIZED_FLASH_STATUSES:
                log_with_context(
                    logger,
                    logging.INFO,
                    "Flash order already finalized, skipping (idempotent no-op)",
                    correlation_id=message.correlation_id,
                    order_id=message.order_id,
                )
                return "duplicate"
            log_with_context(
                logger,
                logging.WARNING,
                "Flash order transaction canceled but order is not finalized; retrying",
                correlation_id=message.correlation_id,
                order_id=message.order_id,
            )
            raise ProcessingFailure(
                f"Flash order {message.order_id} is not in a finalizable state"
            ) from exc

        failed_inventory_indexes = sorted(
            index for index in failed_indexes if 0 <= index < len(message.items)
        )
        if not failed_inventory_indexes:
            log_with_context(
                logger,
                logging.WARNING,
                "Flash order transaction canceled without a recognized condition failure; retrying",
                correlation_id=message.correlation_id,
                order_id=message.order_id,
            )
            raise ProcessingFailure(
                f"Unrecognized transaction cancellation for flash order {message.order_id}"
            ) from exc

        rejection_status = _classify_inventory_failure(
            message,
            failed_inventory_indexes,
            inventory_table,
        )
        if rejection_status is None:
            log_with_context(
                logger,
                logging.WARNING,
                "Unable to attribute flash order cancellation; retrying",
                correlation_id=message.correlation_id,
                order_id=message.order_id,
            )
            raise ProcessingFailure(
                f"Unable to determine rejection reason for flash order {message.order_id}"
            ) from exc

        return _record_terminal_rejection(message, rejection_status, now, orders_table)

    log_with_context(
        logger,
        logging.INFO,
        "Flash order confirmed and inventory reserved",
        correlation_id=message.correlation_id,
        order_id=message.order_id,
    )
    return STATUS_CONFIRMED


def _process_legacy_order(message_body: dict) -> str:
    """Legacy order path: returns 'created', 'duplicate', or raises ProcessingFailure."""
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
        if _error_code(exc) == "ConditionalCheckFailedException":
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


def process_single_order(message_body: dict) -> str:
    """Dispatch one SQS message to the flash or legacy processor.

    Legacy returns 'created' or 'duplicate'. Flash returns 'confirmed',
    'duplicate' (already finalized), 'rejected_out_of_stock', or
    'rejected_price_changed'. Retryable failures raise ProcessingFailure.
    """
    if _is_flash_message(message_body):
        outcome = _process_flash_order(message_body)
        if outcome == STATUS_CONFIRMED:
            emit_business_metric(METRIC_ORDERS_CONFIRMED)
        elif outcome == STATUS_REJECTED_OUT_OF_STOCK:
            emit_business_metric(
                METRIC_ORDER_REJECTIONS, outcome=OUTCOME_OUT_OF_STOCK
            )
        elif outcome == STATUS_REJECTED_PRICE_CHANGED:
            emit_business_metric(
                METRIC_ORDER_REJECTIONS, outcome=OUTCOME_PRICE_CHANGED
            )
        return outcome
    outcome = _process_legacy_order(message_body)
    if outcome == "created":
        emit_business_metric(METRIC_ORDERS_CONFIRMED)
    return outcome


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
