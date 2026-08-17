"""Order schema validation — plain Python, no framework dependency, so it
can run identically inside a Lambda (API Gateway handler) and a plain
pytest test without pulling in FastAPI/pydantic for something this small.
"""
from __future__ import annotations

from dataclasses import dataclass

# Sentinel SKU that deterministically fails processing — used only by tests
# and the demo script to exercise the retry/DLQ path without needing a
# randomly-flaky failure condition. Documented here, not hidden.
FORCED_FAILURE_SKU = "FAIL-SKU-FORCE-ERROR"

PRICE_TOLERANCE = 0.01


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
