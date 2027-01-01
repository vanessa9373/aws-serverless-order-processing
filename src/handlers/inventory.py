"""Read-only inventory query handler for flash sales.

The API Gateway route is intentionally read-only:
``GET /sales/{sale_id}/inventory``. Inventory creation lives in the separate
``handlers.inventory_admin`` Lambda, which has no API Gateway route and is
only invoked by trusted administrative callers.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Iterable
from decimal import Decimal
from urllib.parse import unquote

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

from common.config import aws_region, inventory_table_name
from common.pricing import round_currency
from common.schema import ValidationError

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100
# DynamoDB key limits: keep validation failures as 400s instead of letting
# DynamoDB reject the request with an unhandled ValidationException.
MAX_SALE_ID_BYTES = 2048
MAX_SKU_BYTES = 1024

_SALE_INVENTORY_PATH = re.compile(r"^/sales/([^/]+)/inventory/?$")


class InventoryNotFoundError(LookupError):
    """Raised when a sale or requested SKU has no inventory record."""

    def __init__(self, sale_id: str, missing_skus: list[str] | None = None):
        self.sale_id = sale_id
        self.missing_skus = missing_skus or []
        if self.missing_skus:
            detail = f"missing SKUs: {', '.join(self.missing_skus)}"
        else:
            detail = "no inventory found for sale"
        super().__init__(f"Inventory lookup failed for sale {sale_id!r}: {detail}")


def _table():
    return boto3.resource("dynamodb", region_name=aws_region()).Table(inventory_table_name())


def _response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def validate_sale_id(sale_id: object) -> str:
    if not isinstance(sale_id, str) or not sale_id.strip():
        raise ValidationError(["sale_id is required and must be a non-empty string"])
    normalized = sale_id.strip()
    if len(normalized.encode("utf-8")) > MAX_SALE_ID_BYTES:
        raise ValidationError([f"sale_id must be at most {MAX_SALE_ID_BYTES} UTF-8 bytes"])
    return normalized


def _encode_next_token(key: dict) -> str:
    raw = json.dumps(key, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_next_token(token: object, sale_id: str) -> dict:
    if not isinstance(token, str) or not token:
        raise ValidationError(["next_token must be a non-empty string"])
    try:
        padded = token + "=" * (-len(token) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8")
        key = json.loads(decoded)
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise ValidationError(["next_token is not valid"]) from exc

    if (
        not isinstance(key, dict)
        or set(key) != {"sale_id", "sku"}
        or not all(isinstance(value, str) for value in key.values())
    ):
        raise ValidationError(["next_token is not valid"])
    token_sku = key["sku"]
    if not token_sku or token_sku != token_sku.strip():
        raise ValidationError(["next_token is not valid"])
    if len(token_sku.encode("utf-8")) > MAX_SKU_BYTES:
        raise ValidationError(["next_token is not valid"])
    if key["sale_id"] != sale_id:
        raise ValidationError(["next_token does not belong to this sale"])
    return key


def _format_inventory_item(item: dict) -> dict:
    return {
        "sku": item["sku"],
        "total_stock": int(item["total_stock"]),
        "available": int(item["available"]),
        "reserved": int(item["reserved"]),
        "unit_price": format(round_currency(item["unit_price"]), "f"),
    }


def list_inventory(
    sale_id: object,
    *,
    limit: int | None = None,
    next_token: str | None = None,
) -> dict:
    """Return one page of inventory for a sale using DynamoDB Query."""
    normalized_sale_id = validate_sale_id(sale_id)
    if limit is None:
        limit = DEFAULT_PAGE_SIZE
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValidationError([f"limit must be an integer between 1 and {MAX_PAGE_SIZE}"])

    exclusive_start_key = (
        _decode_next_token(next_token, normalized_sale_id) if next_token else None
    )
    query_kwargs = {
        "KeyConditionExpression": Key("sale_id").eq(normalized_sale_id),
        "Limit": limit,
    }
    if exclusive_start_key is not None:
        query_kwargs["ExclusiveStartKey"] = exclusive_start_key

    response = _table().query(**query_kwargs)
    raw_items = response.get("Items", [])
    last_evaluated_key = response.get("LastEvaluatedKey")
    if not raw_items and exclusive_start_key is None and not last_evaluated_key:
        raise InventoryNotFoundError(normalized_sale_id)

    body = {
        "sale_id": normalized_sale_id,
        "items": [_format_inventory_item(item) for item in raw_items],
    }
    if last_evaluated_key:
        body["next_token"] = _encode_next_token(last_evaluated_key)
    return body


def get_unit_prices(sale_id: object, skus: Iterable[str]) -> dict[str, Decimal]:
    """Load authoritative unit prices from inventory for server-side pricing.

    Uses strongly consistent reads so downstream order pricing never relies
    on stale prices. Raises ``InventoryNotFoundError`` if any SKU is missing.
    """
    normalized_sale_id = validate_sale_id(sale_id)
    if isinstance(skus, (str, bytes)) or not isinstance(skus, Iterable):
        raise ValidationError(["skus must be an iterable of non-empty strings"])
    normalized_skus: list[str] = []
    errors: list[str] = []
    for i, sku in enumerate(skus):
        if not isinstance(sku, str) or not sku.strip():
            errors.append(f"skus[{i}] must be a non-empty string")
        else:
            normalized_sku = sku.strip()
            if len(normalized_sku.encode("utf-8")) > MAX_SKU_BYTES:
                errors.append(f"skus[{i}] must be at most {MAX_SKU_BYTES} UTF-8 bytes")
            else:
                normalized_skus.append(normalized_sku)
    if errors:
        raise ValidationError(errors)

    table = _table()
    prices: dict[str, Decimal] = {}
    missing: list[str] = []
    for sku in dict.fromkeys(normalized_skus):
        response = table.get_item(
            Key={"sale_id": normalized_sale_id, "sku": sku},
            ConsistentRead=True,
        )
        item = response.get("Item")
        if not item:
            missing.append(sku)
            continue
        prices[sku] = round_currency(item["unit_price"])

    if missing:
        raise InventoryNotFoundError(normalized_sale_id, missing)
    return prices


def _extract_sale_id(event: dict) -> object:
    path_params = event.get("pathParameters") or {}
    if isinstance(path_params, dict) and "sale_id" in path_params:
        return path_params.get("sale_id")
    raw_path = event.get("rawPath") or event.get("path")
    if isinstance(raw_path, str):
        match = _SALE_INVENTORY_PATH.match(raw_path)
        if match:
            return unquote(match.group(1))
    return None


def _http_method(event: dict) -> str | None:
    request_context = event.get("requestContext")
    if isinstance(request_context, dict):
        http = request_context.get("http")
        if isinstance(http, dict) and http.get("method"):
            return str(http["method"]).upper()
    if event.get("httpMethod"):
        return str(event["httpMethod"]).upper()
    return None


def _handle_get(event: dict) -> dict:
    query_params = event.get("queryStringParameters") or {}
    if not isinstance(query_params, dict):
        query_params = {}

    limit_value = query_params.get("limit")
    limit: int | None = None
    if limit_value is not None:
        try:
            limit = int(limit_value)
        except (TypeError, ValueError):
            return _response(400, {"errors": [f"limit must be an integer between 1 and {MAX_PAGE_SIZE}"]})
        if isinstance(limit_value, bool):
            return _response(400, {"errors": [f"limit must be an integer between 1 and {MAX_PAGE_SIZE}"]})

    try:
        page = list_inventory(
            _extract_sale_id(event),
            limit=limit,
            next_token=query_params.get("next_token"),
        )
    except ValidationError as exc:
        return _response(400, {"errors": exc.errors})
    except InventoryNotFoundError as exc:
        return _response(404, {"error": "inventory_not_found", "sale_id": exc.sale_id})
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ValidationException":
            return _response(400, {"errors": ["invalid inventory request"]})
        raise

    return _response(200, page)


def lambda_handler(event: dict, context: object = None) -> dict:
    if not isinstance(event, dict):
        return _response(400, {"errors": ["request must be a JSON object"]})

    method = _http_method(event)
    if method is None:
        return _response(403, {"error": "http_get_only"})
    if method != "GET":
        # Inventory writes must never be reachable through this read-only handler.
        return _response(405, {"error": "method_not_allowed"})
    return _handle_get(event)
