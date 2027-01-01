"""Flash-sale order intake handler: ``POST /sales/{sale_id}/orders``.

Order intake uses the transactional outbox pattern: a single DynamoDB
``TransactWriteItems`` call writes the order, the idempotency record, and an
``ORDER_QUEUED`` outbox event, while condition-checking every requested
inventory item's authoritative unit price. This handler never calls SQS --
the Phase 4 outbox publisher is responsible for delivering outbox events.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import re
import time
import uuid
from urllib.parse import unquote

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from common.auth import AuthenticationError, extract_verified_subject
from common.config import (
    aws_region,
    idempotency_table_name,
    inventory_table_name,
    orders_table_name,
    outbox_table_name,
)
from common.logging_utils import (
    get_logger,
    log_with_context,
    new_correlation_id,
    normalize_correlation_id,
)
from common.metrics import (
    METRIC_DUPLICATE_ORDER_REPLAYS,
    METRIC_IDEMPOTENCY_CONFLICTS,
    METRIC_ORDERS_SUBMITTED,
    emit_business_metric,
)
from common.pricing import PricedOrder, canonicalize_request, price_order, request_hash
from common.schema import FlashOrder, ValidationError, validate_flash_order
from handlers.inventory import InventoryNotFoundError, get_unit_prices, validate_sale_id

logger = get_logger(__name__)

IDEMPOTENCY_TTL_SECONDS = 24 * 60 * 60
# Clients may send up to 1024 UTF-8 bytes for Idempotency-Key. The stored
# DynamoDB range key is a fixed-length derived digest (see
# ``derive_idempotency_key``) scoped to the sale, verified subject, and client
# key, so key reuse by one customer can never collide with another customer.
MAX_IDEMPOTENCY_KEY_BYTES = 1024
IDEMPOTENCY_KEY_VERSION = "v1"
MAX_TRANSACTION_ATTEMPTS = 3

ORDER_INDEX = 0
IDEMPOTENCY_INDEX = 1
OUTBOX_INDEX = 2
INVENTORY_START_INDEX = 3

_SALE_ORDERS_PATH = re.compile(r"^/sales/([^/]+)/orders/?$")


class IdempotencyConflictError(Exception):
    """Raised when an idempotency key is reused with a different payload."""

    def __init__(self, sale_id: str, idempotency_key: str):
        self.sale_id = sale_id
        self.idempotency_key = idempotency_key
        super().__init__(
            f"Idempotency key {idempotency_key!r} for sale {sale_id!r} was reused "
            "with a different request payload"
        )


class InventoryPriceChangedError(Exception):
    """Raised when an inventory price/SKU changes between read and transaction."""

    def __init__(self, sale_id: str, skus: list[str]):
        self.sale_id = sale_id
        self.skus = skus
        super().__init__(
            f"Inventory changed while pricing sale {sale_id!r}: {', '.join(skus)}"
        )


class OrderTransactionConflictError(Exception):
    """Raised when the order transaction cannot be completed after retries."""


class OrderConsistencyError(Exception):
    """Raised when an idempotency record points to a missing or invalid order."""

    def __init__(self, order_id: object):
        self.order_id = order_id
        super().__init__(
            f"Idempotency record references missing or invalid order {order_id!r}"
        )


def _client():
    return boto3.client("dynamodb", region_name=aws_region())


def _table(name: str):
    return boto3.resource("dynamodb", region_name=aws_region()).Table(name)


def _response(status_code: int, body: dict) -> dict:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def _headers(event: dict) -> dict[str, str]:
    normalized: dict[str, str] = {}
    raw_headers = event.get("headers")
    if isinstance(raw_headers, dict):
        for name, value in raw_headers.items():
            if isinstance(name, str) and value is not None:
                normalized.setdefault(name.lower(), str(value))
    multi_headers = event.get("multiValueHeaders")
    if isinstance(multi_headers, dict):
        for name, values in multi_headers.items():
            if not isinstance(name, str) or name.lower() in normalized:
                continue
            if isinstance(values, list) and values and values[0] is not None:
                normalized[name.lower()] = str(values[0])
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


def _extract_sale_id(event: dict) -> str:
    path_params = event.get("pathParameters")
    if isinstance(path_params, dict) and "sale_id" in path_params:
        # API Gateway pathParameters are already decoded; use them as-is to
        # match handlers.inventory._extract_sale_id semantics.
        return validate_sale_id(path_params.get("sale_id"))

    raw_path = event.get("rawPath") or event.get("path")
    if isinstance(raw_path, str):
        match = _SALE_ORDERS_PATH.match(raw_path)
        if match:
            return validate_sale_id(unquote(match.group(1)))
    return validate_sale_id(None)


def _extract_idempotency_key(event: dict) -> str:
    raw_key = _headers(event).get("idempotency-key")
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValidationError(["Idempotency-Key header is required"])
    key = raw_key.strip()
    if len(key.encode("utf-8")) > MAX_IDEMPOTENCY_KEY_BYTES:
        raise ValidationError(
            [f"Idempotency-Key header must be at most {MAX_IDEMPOTENCY_KEY_BYTES} UTF-8 bytes"]
        )
    return key


def _parse_body(event: dict) -> dict:
    body = event.get("body")
    if body is None:
        raise ValidationError(["request body is required"])

    if isinstance(body, str) and event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
            raise ValidationError(["request body is not valid base64 JSON"]) from exc

    if isinstance(body, str):
        if not body.strip():
            raise ValidationError(["request body is required"])
        try:
            parsed = json.loads(body)
        except ValueError as exc:
            raise ValidationError(["Request body is not valid JSON"]) from exc
    else:
        parsed = body

    if not isinstance(parsed, dict):
        raise ValidationError(["request body must be a JSON object"])
    return parsed


def derive_idempotency_key(
    sale_id: str,
    owner_subject: str,
    client_idempotency_key: str,
) -> str:
    """Derive a deterministic, customer-scoped DynamoDB idempotency range key.

    The canonical tuple includes the normalized sale ID, the verified JWT
    subject, and the client-supplied Idempotency-Key, so the same client key
    used by two customers maps to two independent records. Hashing the
    canonical JSON avoids delimiter/concatenation ambiguity and yields a fixed
    67-byte key (``v1:<sha256>``) well within DynamoDB's 1024-byte key limit.
    """
    canonical = canonicalize_request(
        {
            "sale_id": sale_id,
            "owner_subject": owner_subject,
            "client_idempotency_key": client_idempotency_key,
        }
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{IDEMPOTENCY_KEY_VERSION}:{digest}"


def _request_digest(sale_id: str, order: FlashOrder) -> str:
    """Hash the normalized semantic request deterministically.

    Dictionary key order and item ordering are canonicalized away, while
    different quantities, verified customers/subjects, SKUs, or sales produce
    a different digest.
    """
    normalized_payload = {
        "sale_id": sale_id,
        "owner_subject": order.customer_id,
        "items": [
            {"sku": item.sku, "quantity": item.quantity}
            for item in sorted(order.items, key=lambda item: item.sku)
        ],
    }
    return request_hash(normalized_payload)


def _get_idempotency_record(sale_id: str, idempotency_key: str) -> dict | None:
    response = _table(idempotency_table_name()).get_item(
        Key={"sale_id": sale_id, "idempotency_key": idempotency_key},
        ConsistentRead=True,
    )
    return response.get("Item")


def _get_order(order_id: str) -> dict | None:
    response = _table(orders_table_name()).get_item(
        Key={"order_id": order_id},
        ConsistentRead=True,
    )
    return response.get("Item")


def _duplicate_body(order_id: str, status: str, correlation_id: str) -> dict:
    return {
        "order_id": order_id,
        "status": status,
        "correlation_id": correlation_id,
        "duplicate": True,
    }


def _resolve_existing_record(
    sale_id: str,
    idempotency_key: str,
    request_digest: str,
    correlation_id: str,
    owner_subject: str,
) -> dict | None:
    """Resolve an existing idempotency record into a replay or conflict.

    Uses strongly consistent reads for both the idempotency record and the
    referenced order status. Returns ``None`` if no idempotency record exists
    so the caller can retry after a vanished/TTL-expired record. The derived
    range key already scopes records by subject; the stored ``owner_subject``
    is also checked so a legacy/unowned record can never be replayed.
    """
    record = _get_idempotency_record(sale_id, idempotency_key)
    if record is None:
        return None
    if record.get("owner_subject") != owner_subject:
        raise IdempotencyConflictError(sale_id, idempotency_key)
    if record.get("request_hash") != request_digest:
        raise IdempotencyConflictError(sale_id, idempotency_key)

    order_id = record.get("order_id")
    if not isinstance(order_id, str) or not order_id:
        raise OrderConsistencyError(order_id)
    order = _get_order(order_id)
    if order is None:
        raise OrderConsistencyError(order_id)
    status = order.get("status")
    if not isinstance(status, str) or not status:
        raise OrderConsistencyError(order_id)
    return _duplicate_body(order_id, status, correlation_id)


def _outbox_payload(
    order_id: str,
    sale_id: str,
    order: FlashOrder,
    priced_order: PricedOrder,
    correlation_id: str,
    request_digest: str,
    idempotency_key: str,
) -> dict:
    return {
        "order_id": order_id,
        "sale_id": sale_id,
        "customer_id": order.customer_id,
        "items": [
            {
                "sku": item.sku,
                "quantity": item.quantity,
                "unit_price": format(item.unit_price, "f"),
                "line_total": format(item.line_total, "f"),
            }
            for item in priced_order.items
        ],
        "total": format(priced_order.total, "f"),
        "correlation_id": correlation_id,
        "request_hash": request_digest,
        "idempotency_key": idempotency_key,
    }


def _build_transaction(
    *,
    order_id: str,
    outbox_id: str,
    sale_id: str,
    idempotency_key: str,
    client_idempotency_key: str,
    order: FlashOrder,
    priced_order: PricedOrder,
    correlation_id: str,
    request_digest: str,
    now: int,
) -> list[dict]:
    order_item = {
        "order_id": {"S": order_id},
        "sale_id": {"S": sale_id},
        "customer_id": {"S": order.customer_id},
        "owner_subject": {"S": order.customer_id},
        "items": {
            "L": [
                {
                    "M": {
                        "sku": {"S": item.sku},
                        "quantity": {"N": str(item.quantity)},
                        "unit_price": {"N": format(item.unit_price, "f")},
                        "line_total": {"N": format(item.line_total, "f")},
                    }
                }
                for item in priced_order.items
            ]
        },
        "total": {"N": format(priced_order.total, "f")},
        "correlation_id": {"S": correlation_id},
        "request_hash": {"S": request_digest},
        "idempotency_key": {"S": idempotency_key},
        "status": {"S": "queued"},
        "created_at": {"N": str(now)},
        "updated_at": {"N": str(now)},
    }
    idempotency_item = {
        "sale_id": {"S": sale_id},
        "idempotency_key": {"S": idempotency_key},
        "client_idempotency_key": {"S": client_idempotency_key},
        "owner_subject": {"S": order.customer_id},
        "order_id": {"S": order_id},
        "request_hash": {"S": request_digest},
        "created_at": {"N": str(now)},
        "expires_at": {"N": str(now + IDEMPOTENCY_TTL_SECONDS)},
    }
    payload = _outbox_payload(
        order_id,
        sale_id,
        order,
        priced_order,
        correlation_id,
        request_digest,
        idempotency_key,
    )
    outbox_item = {
        "outbox_id": {"S": outbox_id},
        "order_id": {"S": order_id},
        "sale_id": {"S": sale_id},
        "event_type": {"S": "ORDER_QUEUED"},
        "payload": {
            "S": json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        },
        "status": {"S": "PENDING"},
        "created_at": {"N": str(now)},
    }

    transact_items = [
        {
            "Put": {
                "TableName": orders_table_name(),
                "Item": order_item,
                "ConditionExpression": "attribute_not_exists(order_id)",
            }
        },
        {
            "Put": {
                "TableName": idempotency_table_name(),
                "Item": idempotency_item,
                "ConditionExpression": "attribute_not_exists(idempotency_key)",
            }
        },
        {
            "Put": {
                "TableName": outbox_table_name(),
                "Item": outbox_item,
                "ConditionExpression": "attribute_not_exists(outbox_id)",
            }
        },
    ]
    for item in priced_order.items:
        transact_items.append(
            {
                "ConditionCheck": {
                    "TableName": inventory_table_name(),
                    "Key": {
                        "sale_id": {"S": sale_id},
                        "sku": {"S": item.sku},
                    },
                    "ConditionExpression": (
                        "attribute_exists(#sku) AND #unit_price = :expected_unit_price"
                    ),
                    "ExpressionAttributeNames": {
                        "#sku": "sku",
                        "#unit_price": "unit_price",
                    },
                    "ExpressionAttributeValues": {
                        ":expected_unit_price": {"N": format(item.unit_price, "f")}
                    },
                }
            }
        )
    return transact_items


def _cancellation_reasons(exc: ClientError) -> list:
    reasons = exc.response.get("CancellationReasons") or []
    return reasons if isinstance(reasons, list) else []


def _reason_code(reasons: list, index: int) -> str | None:
    if 0 <= index < len(reasons) and isinstance(reasons[index], dict):
        return reasons[index].get("Code")
    return None


def place_flash_order(
    sale_id: object,
    owner_subject: str,
    idempotency_key: str,
    payload: object,
    correlation_id: str,
) -> tuple[int, dict]:
    """Place one flash-sale order atomically for a verified customer.

    Returns ``(status_code, response_body)``. Raises ``ValidationError``,
    ``InventoryNotFoundError``, ``IdempotencyConflictError``,
    ``OrderConsistencyError``, ``InventoryPriceChangedError``, or
    ``OrderTransactionConflictError`` for caller-mapped errors.
    """
    normalized_sale_id = validate_sale_id(sale_id)
    order = validate_flash_order(payload, owner_subject)
    request_digest = _request_digest(normalized_sale_id, order)
    derived_idempotency_key = derive_idempotency_key(
        normalized_sale_id, order.customer_id, idempotency_key
    )

    existing_body = _resolve_existing_record(
        normalized_sale_id,
        derived_idempotency_key,
        request_digest,
        correlation_id,
        order.customer_id,
    )
    if existing_body is not None:
        log_with_context(
            logger,
            logging.INFO,
            "Duplicate flash order request; returning existing order",
            correlation_id=correlation_id,
            order_id=existing_body["order_id"],
        )
        return 200, existing_body

    unit_prices = get_unit_prices(
        normalized_sale_id, [item.sku for item in order.items]
    )
    try:
        priced_order = price_order(order.items, unit_prices)
    except ValueError as exc:
        raise ValidationError([str(exc)]) from exc

    now = int(time.time())
    for attempt in range(MAX_TRANSACTION_ATTEMPTS):
        order_id = str(uuid.uuid4())
        outbox_id = str(uuid.uuid4())
        transact_items = _build_transaction(
            order_id=order_id,
            outbox_id=outbox_id,
            sale_id=normalized_sale_id,
            idempotency_key=derived_idempotency_key,
            client_idempotency_key=idempotency_key,
            order=order,
            priced_order=priced_order,
            correlation_id=correlation_id,
            request_digest=request_digest,
            now=now,
        )
        try:
            _client().transact_write_items(TransactItems=transact_items)
        except BotoCoreError:
            # SDK/transport errors (for example a read timeout) are ambiguous:
            # the transaction may already have committed. Never retry the
            # transaction here with a fresh order_id; let the caller receive a
            # controlled 503 and retry later with the same Idempotency-Key.
            raise
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code")
            if error_code != "TransactionCanceledException":
                if error_code == "ValidationException":
                    raise ValidationError(
                        ["order request could not be processed"]
                    ) from exc
                raise

            reasons = _cancellation_reasons(exc)
            if _reason_code(reasons, IDEMPOTENCY_INDEX) == "ConditionalCheckFailed":
                # A concurrent request with the same key may have committed
                # between our pre-read and the transaction. Re-read the
                # idempotency record consistently and resolve accordingly.
                existing_body = _resolve_existing_record(
                    normalized_sale_id,
                    derived_idempotency_key,
                    request_digest,
                    correlation_id,
                    order.customer_id,
                )
                if existing_body is not None:
                    log_with_context(
                        logger,
                        logging.INFO,
                        "Concurrent duplicate flash order resolved as existing order",
                        correlation_id=correlation_id,
                        order_id=existing_body["order_id"],
                    )
                    return 200, existing_body
                if attempt + 1 < MAX_TRANSACTION_ATTEMPTS:
                    continue
                raise OrderTransactionConflictError(
                    f"Idempotency transaction conflict for sale {normalized_sale_id!r}"
                ) from exc

            changed_skus = [
                item.sku
                for offset, item in enumerate(priced_order.items)
                if _reason_code(reasons, INVENTORY_START_INDEX + offset)
                == "ConditionalCheckFailed"
            ]
            if changed_skus:
                raise InventoryPriceChangedError(normalized_sale_id, changed_skus) from exc

            if _reason_code(reasons, ORDER_INDEX) == "ConditionalCheckFailed":
                # UUID collision on order_id: safe to retry with a new one.
                pass
            elif _reason_code(reasons, OUTBOX_INDEX) == "ConditionalCheckFailed":
                # UUID collision on outbox_id: safe to retry with a new one.
                pass
            if attempt + 1 < MAX_TRANSACTION_ATTEMPTS:
                log_with_context(
                    logger,
                    logging.WARNING,
                    "Retrying flash order transaction after cancellation",
                    correlation_id=correlation_id,
                )
                continue
            raise OrderTransactionConflictError(
                f"Order transaction conflicted for sale {normalized_sale_id!r}"
            ) from exc

        log_with_context(
            logger,
            logging.INFO,
            "Flash order queued",
            correlation_id=correlation_id,
            order_id=order_id,
        )
        return 202, {
            "order_id": order_id,
            "status": "queued",
            "correlation_id": correlation_id,
            "duplicate": False,
        }

    raise OrderTransactionConflictError(
        f"Order transaction conflicted for sale {normalized_sale_id!r}"
    )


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
            "Flash order request was not authenticated",
            correlation_id=correlation_id,
        )
        return _response(401, {"error": "unauthorized"})

    method = _http_method(event)
    if method is not None and method != "POST":
        return _response(405, {"error": "method_not_allowed"})

    try:
        sale_id = _extract_sale_id(event)
        idempotency_key = _extract_idempotency_key(event)
        payload = _parse_body(event)
        status_code, body = place_flash_order(
            sale_id, owner_subject, idempotency_key, payload, correlation_id
        )
    except ValidationError as exc:
        log_with_context(
            logger,
            logging.WARNING,
            "Flash order failed validation",
            correlation_id=correlation_id,
        )
        return _response(400, {"errors": exc.errors})
    except IdempotencyConflictError:
        log_with_context(
            logger,
            logging.WARNING,
            "Idempotency key reused with different payload",
            correlation_id=correlation_id,
        )
        emit_business_metric(METRIC_IDEMPOTENCY_CONFLICTS)
        return _response(409, {"error": "idempotency_conflict"})
    except OrderConsistencyError as exc:
        log_with_context(
            logger,
            logging.ERROR,
            "Idempotency record references missing or invalid order",
            correlation_id=correlation_id,
            order_id=str(exc.order_id),
        )
        return _response(500, {"error": "order_consistency_error"})
    except InventoryNotFoundError as exc:
        body = {"error": "inventory_not_found", "sale_id": exc.sale_id}
        if exc.missing_skus:
            body["missing_skus"] = exc.missing_skus
        return _response(404, body)
    except InventoryPriceChangedError as exc:
        return _response(
            409,
            {
                "error": "inventory_price_changed",
                "sale_id": exc.sale_id,
                "skus": exc.skus,
            },
        )
    except OrderTransactionConflictError:
        return _response(409, {"error": "transaction_conflict"})
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ValidationException":
            return _response(400, {"errors": ["order request could not be processed"]})
        logger.exception("Unexpected AWS error placing flash order")
        return _response(503, {"error": "service_unavailable"})
    except BotoCoreError:
        # The transaction or an earlier DynamoDB read may have failed after
        # the request was sent. Do not assume rollback; the same-key retry
        # resolves the committed idempotency record or proceeds cleanly.
        logger.exception("AWS SDK error while placing flash order")
        return _response(503, {"error": "service_unavailable"})

    if status_code == 202 and body.get("duplicate") is False:
        emit_business_metric(METRIC_ORDERS_SUBMITTED)
    elif status_code == 200 and body.get("duplicate") is True:
        emit_business_metric(METRIC_DUPLICATE_ORDER_REPLAYS)

    return _response(status_code, body)
