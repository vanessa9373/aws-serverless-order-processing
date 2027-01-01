"""Decimal-based server-side pricing and deterministic request hashing.

Money is represented with :class:`decimal.Decimal` and rounded to two
decimal places with ``ROUND_HALF_UP``. Floats are accepted only at input
boundaries and immediately converted via ``str()``; they are never used in
floating-point arithmetic.

Request hashing serializes JSON-like data canonically (sorted object keys,
compact separators, no insignificant whitespace) and hashes the UTF-8 bytes
with SHA-256, so the same semantic request always produces the same digest.
``Decimal`` values are tag-encoded as ``{"$decimal": "<fixed-point>"}`` so
they cannot collide with ordinary JSON strings.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

CURRENCY_QUANTUM = Decimal("0.01")

MoneyInput = Decimal | int | float | str


def to_decimal(value: MoneyInput) -> Decimal:
    """Convert a supported numeric input to a finite ``Decimal``.

    ``float`` inputs are converted through their string representation so
    binary floating-point noise is not carried into Decimal arithmetic.
    """
    if isinstance(value, bool):
        raise ValueError("boolean is not a valid decimal value")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float is not a valid decimal value")
        result = Decimal(str(value))
    elif isinstance(value, str):
        try:
            result = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal value: {value!r}") from exc
    else:
        raise TypeError(f"unsupported decimal value type: {type(value).__name__}")

    if not result.is_finite():
        raise ValueError(f"non-finite decimal value: {value!r}")
    return result


def round_currency(value: MoneyInput) -> Decimal:
    """Round a monetary value to two decimal places (half up)."""
    try:
        return to_decimal(value).quantize(CURRENCY_QUANTUM, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValueError(f"currency value out of range: {value!r}") from exc


def calculate_line_total(unit_price: MoneyInput, quantity: int) -> Decimal:
    """Return ``unit_price * quantity`` rounded to two decimal places."""
    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        raise ValueError("quantity must be a positive integer")
    price = to_decimal(unit_price)
    if price < 0:
        raise ValueError("unit_price must not be negative")
    return round_currency(price * quantity)


def calculate_order_total(line_totals: Iterable[MoneyInput]) -> Decimal:
    """Sum line totals with Decimal arithmetic and round to two decimals."""
    total = Decimal("0")
    for line_total in line_totals:
        total += to_decimal(line_total)
    return round_currency(total)


@dataclass(frozen=True)
class PricedItem:
    sku: str
    quantity: int
    unit_price: Decimal
    line_total: Decimal


@dataclass(frozen=True)
class PricedOrder:
    items: list[PricedItem]
    total: Decimal


def price_order(
    items: Iterable[Any],
    unit_prices: Mapping[str, MoneyInput],
) -> PricedOrder:
    """Price validated order items using authoritative server-side prices.

    ``items`` may contain mappings (``{"sku": ..., "quantity": ...}``) or
    objects exposing ``sku`` and ``quantity`` attributes. ``unit_prices``
    maps SKU to the authoritative unit price; every SKU must be present.
    """
    priced_items: list[PricedItem] = []
    for item in items:
        if isinstance(item, Mapping):
            sku = item.get("sku")
            quantity = item.get("quantity")
        else:
            sku = getattr(item, "sku", None)
            quantity = getattr(item, "quantity", None)

        if not isinstance(sku, str) or not sku.strip():
            raise ValueError("sku must be a non-empty string")
        sku = sku.strip()
        if sku not in unit_prices:
            raise ValueError(f"missing unit_price for SKU {sku!r}")

        unit_price = round_currency(unit_prices[sku])
        line_total = calculate_line_total(unit_price, quantity)
        priced_items.append(
            PricedItem(
                sku=sku,
                quantity=quantity,
                unit_price=unit_price,
                line_total=line_total,
            )
        )

    total = calculate_order_total(item.line_total for item in priced_items)
    return PricedOrder(items=priced_items, total=total)


def _canonical_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"non-finite decimal value: {value!r}")
        # Tag Decimals so they cannot collide with plain JSON strings, and
        # format with exact fixed-point digits (no context rounding).
        decimal_text = "0" if value == 0 else format(value, "f")
        return {"$decimal": decimal_text}
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise TypeError("canonical request object keys must be strings")
        return {key: _canonical_value(value[key]) for key in sorted(value)}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float cannot be serialized")
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return _canonical_value(asdict(value))
    raise TypeError(f"value of type {type(value).__name__} is not canonical-JSON serializable")


def canonicalize_request(request: Any) -> str:
    """Serialize a request deterministically as canonical compact JSON."""
    canonical = _canonical_value(request)
    return json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def request_hash(request: Any) -> str:
    """Return the lowercase SHA-256 hex digest of a canonical request."""
    return hashlib.sha256(canonicalize_request(request).encode("utf-8")).hexdigest()
