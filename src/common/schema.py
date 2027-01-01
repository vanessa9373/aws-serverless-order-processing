"""Order schema validation — plain Python, no framework dependency, so it
can run identically inside a Lambda (API Gateway handler) and a plain
pytest test without pulling in FastAPI/pydantic for something this small.
"""
from __future__ import annotations

from dataclasses import dataclass

from common.auth import AuthenticationError, normalize_verified_subject

# Sentinel SKU that deterministically fails processing — used only by tests
# and the demo script to exercise the retry/DLQ path without needing a
# randomly-flaky failure condition. Documented here, not hidden.
FORCED_FAILURE_SKU = "FAIL-SKU-FORCE-ERROR"

PRICE_TOLERANCE = 0.01
MAX_ITEMS_PER_ORDER = 20


class ValidationError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("; ".join(errors))


@dataclass
class OrderItem:
    sku: str
    quantity: int
    unit_price: float


@dataclass
class Order:
    order_id: str
    customer_id: str
    items: list[OrderItem]
    total: float


def validate_order(payload: dict) -> Order:
    """Raises ValidationError with every problem found (not just the
    first), so a client fixing their request doesn't have to round-trip
    once per field."""
    errors: list[str] = []

    customer_id = payload.get("customer_id")
    if not customer_id or not isinstance(customer_id, str):
        errors.append("customer_id is required and must be a non-empty string")

    raw_items = payload.get("items")
    items: list[OrderItem] = []
    if not raw_items or not isinstance(raw_items, list):
        errors.append("items is required and must be a non-empty list")
    else:
        for i, raw_item in enumerate(raw_items):
            sku = raw_item.get("sku") if isinstance(raw_item, dict) else None
            quantity = raw_item.get("quantity") if isinstance(raw_item, dict) else None
            unit_price = raw_item.get("unit_price") if isinstance(raw_item, dict) else None

            if not sku or not isinstance(sku, str):
                errors.append(f"items[{i}].sku is required and must be a string")
            if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
                errors.append(f"items[{i}].quantity must be a positive integer")
            if not isinstance(unit_price, (int, float)) or isinstance(unit_price, bool) or unit_price <= 0:
                errors.append(f"items[{i}].unit_price must be a positive number")

            if sku and isinstance(quantity, int) and isinstance(unit_price, (int, float)):
                items.append(OrderItem(sku=sku, quantity=quantity, unit_price=float(unit_price)))

    total = payload.get("total")
    if not isinstance(total, (int, float)) or isinstance(total, bool) or total <= 0:
        errors.append("total must be a positive number")
    elif items:
        expected_total = round(sum(i.quantity * i.unit_price for i in items), 2)
        if abs(expected_total - round(float(total), 2)) > PRICE_TOLERANCE:
            errors.append(f"total ({total}) does not match sum of items ({expected_total})")

    order_id = payload.get("order_id")
    if order_id is not None and not isinstance(order_id, str):
        errors.append("order_id, if provided, must be a string")

    if errors:
        raise ValidationError(errors)

    return Order(
        order_id=order_id or "",  # caller (validate handler) fills in a generated UUID if empty
        customer_id=customer_id,
        items=items,
        total=float(total),
    )


@dataclass
class FlashOrderItem:
    sku: str
    quantity: int


@dataclass
class FlashOrder:
    customer_id: str
    items: list[FlashOrderItem]


def validate_flash_order(payload: dict, verified_subject: str) -> FlashOrder:
    """Validate a flash-sale order request.

    Flash orders only accept ``items`` (``sku`` + ``quantity``). The owner is
    always the verified JWT subject supplied separately by the caller -- a
    request-body ``customer_id`` is rejected so clients cannot assert another
    customer's identity. Prices are always resolved server-side from
    inventory, so any client-supplied ``unit_price`` or ``total`` is rejected
    rather than silently ignored. Duplicate SKUs are rejected to keep the
    request unambiguous and avoid repeated transaction targets for the same
    inventory item.
    """
    if not isinstance(payload, dict):
        raise ValidationError(["request body must be a JSON object"])

    errors: list[str] = []

    subject: str | None = None
    try:
        subject = normalize_verified_subject(verified_subject)
    except AuthenticationError:
        errors.append("verified subject is required and must be a valid string")

    if "customer_id" in payload:
        errors.append(
            "customer_id must not be supplied by the client; it is derived from the verified token subject"
        )

    if "unit_price" in payload:
        errors.append("unit_price must not be supplied by the client; pricing is server-side")
    if "total" in payload:
        errors.append("total must not be supplied by the client; pricing is server-side")
    if "order_id" in payload:
        errors.append("order_id must not be supplied by the client; it is generated server-side")
    for field in payload:
        if field not in {"customer_id", "items", "unit_price", "total", "order_id"}:
            errors.append(f"{field} is not a supported field")

    raw_items = payload.get("items")
    items: list[FlashOrderItem] = []
    seen_skus: set[str] = set()
    if not isinstance(raw_items, list) or not raw_items:
        errors.append("items is required and must be a non-empty list")
    else:
        if len(raw_items) > MAX_ITEMS_PER_ORDER:
            errors.append(f"items must contain at most {MAX_ITEMS_PER_ORDER} entries")
        for i, raw_item in enumerate(raw_items[:MAX_ITEMS_PER_ORDER]):
            if not isinstance(raw_item, dict):
                errors.append(f"items[{i}] must be an object")
                continue

            sku = raw_item.get("sku")
            if isinstance(sku, str):
                sku = sku.strip()
            quantity = raw_item.get("quantity")

            if "unit_price" in raw_item:
                errors.append(
                    f"items[{i}].unit_price must not be supplied by the client; pricing is server-side"
                )
            if "total" in raw_item:
                errors.append(
                    f"items[{i}].total must not be supplied by the client; pricing is server-side"
                )
            if "order_id" in raw_item:
                errors.append(
                    f"items[{i}].order_id must not be supplied by the client; it is generated server-side"
                )
            for field in raw_item:
                if field not in {"sku", "quantity", "unit_price", "total", "order_id"}:
                    errors.append(f"items[{i}].{field} is not a supported field")

            sku_valid = isinstance(sku, str) and bool(sku.strip())
            if not sku_valid:
                errors.append(f"items[{i}].sku is required and must be a non-empty string")
            elif sku in seen_skus:
                errors.append(
                    f"items[{i}].sku {sku!r} is duplicated; combine quantities into a single item"
                )
            else:
                seen_skus.add(sku)

            quantity_valid = (
                isinstance(quantity, int) and not isinstance(quantity, bool) and quantity > 0
            )
            if not quantity_valid:
                errors.append(f"items[{i}].quantity must be a positive integer")

            if sku_valid and quantity_valid:
                items.append(FlashOrderItem(sku=sku, quantity=quantity))

    if errors:
        raise ValidationError(errors)

    assert subject is not None
    return FlashOrder(customer_id=subject, items=items)
