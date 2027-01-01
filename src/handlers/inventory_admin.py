"""Trusted administrative inventory-creation handler.

This handler is intentionally separate from the read-only API inventory
Lambda. It has its own IAM role with ``dynamodb:PutItem`` and is never
connected to an API Gateway route or granted an API Gateway invoke
permission. It accepts only an explicit trusted direct-invocation payload::

    {"operation": "create_inventory", "sale_id": ..., "items": [...]}

API-Gateway-shaped HTTP events are rejected so this write path cannot be
accidentally exposed through an HTTP integration.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from decimal import Decimal

import boto3
from botocore.exceptions import ClientError

from common.config import aws_region, inventory_table_name
from common.logging_utils import get_logger, log_with_context
from common.pricing import round_currency, to_decimal
from common.schema import ValidationError
from handlers.inventory import MAX_SKU_BYTES, validate_sale_id

logger = get_logger(__name__)

MAX_INVENTORY_ITEMS = 100  # DynamoDB TransactWriteItems limit (100 actions)
MAX_STOCK_DIGITS = 38
MAX_STOCK_VALUE = 10**MAX_STOCK_DIGITS

_ALLOWED_DIRECT_FIELDS = frozenset({"operation", "sale_id", "items"})
_HTTP_EVENT_MARKERS = frozenset(
    {
        "version",
        "routeKey",
        "rawPath",
        "rawQueryString",
        "cookies",
        "headers",
        "multiValueHeaders",
        "queryStringParameters",
        "multiValueQueryStringParameters",
        "pathParameters",
        "stageVariables",
        "requestContext",
        "httpMethod",
        "path",
        "body",
        "isBase64Encoded",
    }
)


class InventoryConflictError(Exception):
    """Raised when inventory already exists for one or more requested SKUs."""

    def __init__(self, sale_id: str, skus: list[str] | None = None):
        self.sale_id = sale_id
        self.skus = skus or []
        detail = f"existing SKUs: {', '.join(self.skus)}" if self.skus else "inventory already exists"
        super().__init__(f"Inventory conflict for sale {sale_id!r}: {detail}")


@dataclass(frozen=True)
class InventoryItem:
    sku: str
    stock: int
    unit_price: Decimal


def _client():
    return boto3.client("dynamodb", region_name=aws_region())


def _response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def validate_inventory_items(raw_items: object) -> list[InventoryItem]:
    errors: list[str] = []
    if not isinstance(raw_items, list) or not raw_items:
        raise ValidationError(["items is required and must be a non-empty list"])

    if len(raw_items) > MAX_INVENTORY_ITEMS:
        errors.append(f"items must contain at most {MAX_INVENTORY_ITEMS} entries")

    items: list[InventoryItem] = []
    seen_skus: set[str] = set()
    for i, raw_item in enumerate(raw_items[:MAX_INVENTORY_ITEMS]):
        if not isinstance(raw_item, dict):
            errors.append(f"items[{i}] must be an object")
            continue

        raw_sku = raw_item.get("sku")
        sku = raw_sku.strip() if isinstance(raw_sku, str) else raw_sku
        stock = raw_item.get("stock")
        raw_price = raw_item.get("unit_price")

        sku_valid = isinstance(sku, str) and bool(sku)
        if not sku_valid:
            errors.append(f"items[{i}].sku is required and must be a non-empty string")
        elif len(sku.encode("utf-8")) > MAX_SKU_BYTES:
            errors.append(f"items[{i}].sku must be at most {MAX_SKU_BYTES} UTF-8 bytes")
            sku_valid = False
        elif sku in seen_skus:
            errors.append(
                f"items[{i}].sku {sku!r} is duplicated; combine entries into a single SKU"
            )
        else:
            seen_skus.add(sku)

        stock_valid = isinstance(stock, int) and not isinstance(stock, bool) and stock > 0
        if not stock_valid:
            errors.append(f"items[{i}].stock must be a positive integer")
        elif stock >= MAX_STOCK_VALUE:
            errors.append(
                f"items[{i}].stock exceeds DynamoDB's {MAX_STOCK_DIGITS}-digit number limit"
            )
            stock_valid = False

        price: Decimal | None = None
        if isinstance(raw_price, bool) or raw_price is None:
            errors.append(f"items[{i}].unit_price must be a positive number")
        else:
            try:
                price = round_currency(to_decimal(raw_price))
            except (TypeError, ValueError):
                errors.append(f"items[{i}].unit_price must be a positive number")
            else:
                if price <= 0:
                    errors.append(f"items[{i}].unit_price must be a positive number")
                    price = None

        if sku_valid and stock_valid and price is not None:
            items.append(InventoryItem(sku=sku, stock=stock, unit_price=price))

    if errors:
        raise ValidationError(errors)
    return items


def create_inventory(sale_id: object, raw_items: object) -> list[dict]:
    """Atomically initialize inventory rows for one sale.

    Every SKU is written in a single DynamoDB transaction with a
    ``attribute_not_exists`` condition, so a conflict on any SKU leaves all
    rows untouched and existing stock/prices can never be reset by accident.
    """
    normalized_sale_id = validate_sale_id(sale_id)
    items = validate_inventory_items(raw_items)
    now = int(time.time())
    table_name = inventory_table_name()

    transact_items = []
    for item in items:
        transact_items.append(
            {
                "Put": {
                    "TableName": table_name,
                    "Item": {
                        "sale_id": {"S": normalized_sale_id},
                        "sku": {"S": item.sku},
                        "total_stock": {"N": str(item.stock)},
                        "available": {"N": str(item.stock)},
                        "reserved": {"N": "0"},
                        "unit_price": {"N": format(item.unit_price, "f")},
                        "updated_at": {"N": str(now)},
                    },
                    "ConditionExpression": "attribute_not_exists(sale_id)",
                }
            }
        )

    try:
        _client().transact_write_items(TransactItems=transact_items)
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code == "TransactionCanceledException":
            reasons = exc.response.get("CancellationReasons") or []
            if not isinstance(reasons, list):
                reasons = []
            conflict_indexes = [
                index
                for index, reason in enumerate(reasons)
                if isinstance(reason, dict) and reason.get("Code") == "ConditionalCheckFailed"
            ]
            if conflict_indexes:
                conflict_skus = [items[index].sku for index in conflict_indexes if index < len(items)]
                raise InventoryConflictError(normalized_sale_id, conflict_skus) from exc
        raise

    log_with_context(
        logger,
        logging.INFO,
        f"Inventory initialized for sale {normalized_sale_id} ({len(items)} SKUs)",
        sale_id=normalized_sale_id,
    )
    return [
        {
            "sale_id": normalized_sale_id,
            "sku": item.sku,
            "total_stock": item.stock,
            "available": item.stock,
            "reserved": 0,
            "unit_price": item.unit_price,
            "updated_at": now,
        }
        for item in items
    ]


def _format_created_item(item: dict) -> dict:
    return {
        "sku": item["sku"],
        "total_stock": int(item["total_stock"]),
        "available": int(item["available"]),
        "reserved": int(item["reserved"]),
        "unit_price": format(item["unit_price"], "f"),
    }


def _handle_create(event: dict) -> dict:
    extra_fields = sorted(set(event) - _ALLOWED_DIRECT_FIELDS)
    if extra_fields:
        return _response(
            400,
            {"errors": [f"{field} is not a supported field" for field in extra_fields]},
        )
    if event.get("operation") != "create_inventory":
        return _response(400, {"errors": ["unsupported operation"]})

    try:
        created_items = create_inventory(event.get("sale_id"), event.get("items"))
    except ValidationError as exc:
        return _response(400, {"errors": exc.errors})
    except InventoryConflictError as exc:
        body = {"error": "inventory_already_exists", "sale_id": exc.sale_id}
        if exc.skus:
            body["skus"] = exc.skus
        return _response(409, body)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ValidationException":
            return _response(400, {"errors": ["inventory request could not be processed"]})
        raise

    return _response(
        201,
        {
            "sale_id": created_items[0]["sale_id"],
            "items": [_format_created_item(item) for item in created_items],
            "count": len(created_items),
        },
    )


def lambda_handler(event: dict, context: object = None) -> dict:
    if not isinstance(event, dict):
        return _response(400, {"errors": ["request must be a JSON object"]})

    if any(marker in event for marker in _HTTP_EVENT_MARKERS):
        return _response(403, {"error": "direct_invocation_only"})

    return _handle_create(event)
