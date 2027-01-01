from decimal import Decimal

import pytest

from common.schema import ValidationError
from handlers.inventory import MAX_SALE_ID_BYTES, MAX_SKU_BYTES, validate_sale_id
from handlers.inventory_admin import (
    MAX_INVENTORY_ITEMS,
    MAX_STOCK_DIGITS,
    InventoryItem,
    validate_inventory_items,
)


def _item(**overrides):
    item = {"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"}
    item.update(overrides)
    return item


def test_validate_sale_id_trims_whitespace():
    assert validate_sale_id(" sale-1 ") == "sale-1"


@pytest.mark.parametrize("sale_id", [None, "", "   ", 123, []])
def test_validate_sale_id_rejects_invalid_values(sale_id):
    with pytest.raises(ValidationError) as exc_info:
        validate_sale_id(sale_id)
    assert any("sale_id" in error for error in exc_info.value.errors)


def test_validate_sale_id_rejects_oversized_value():
    with pytest.raises(ValidationError) as exc_info:
        validate_sale_id("s" * (MAX_SALE_ID_BYTES + 1))
    assert any("at most" in error for error in exc_info.value.errors)


def test_validate_inventory_items_preserves_decimal_price():
    items = validate_inventory_items(
        [_item(sku=" PHONE-001 ", stock=100, unit_price="20000.00")]
    )
    assert items == [
        InventoryItem(sku="PHONE-001", stock=100, unit_price=Decimal("20000.00"))
    ]
    assert isinstance(items[0].unit_price, Decimal)
    assert str(items[0].unit_price) == "20000.00"


def test_validate_inventory_items_rounds_decimal_price_half_up():
    items = validate_inventory_items([_item(unit_price="1.005")])
    assert items[0].unit_price == Decimal("1.01")


def test_validate_inventory_items_rejects_duplicate_skus_after_trim():
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items(
            [_item(sku="PHONE-001"), _item(sku=" PHONE-001 ", stock=1, unit_price="1.00")]
        )
    assert any("duplicated" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("raw_items", [None, [], {}, "PHONE-001"])
def test_validate_inventory_items_requires_non_empty_list(raw_items):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items(raw_items)
    assert any("items" in error for error in exc_info.value.errors)


def test_validate_inventory_items_rejects_non_object_item():
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items(["PHONE-001"])
    assert any("items[0]" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("sku", [None, "", "   ", 123])
def test_validate_inventory_items_rejects_missing_or_invalid_sku(sku):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(sku=sku)])
    assert any("sku" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("sku", ["S" * (MAX_SKU_BYTES + 1)])
def test_validate_inventory_items_rejects_oversized_sku(sku):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(sku=sku)])
    assert any("at most" in error for error in exc_info.value.errors)


@pytest.mark.parametrize(
    "stock",
    [0, -1, 1.5, "100", True, False, None, Decimal("1"), 10**MAX_STOCK_DIGITS],
)
def test_validate_inventory_items_rejects_invalid_stock(stock):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(stock=stock)])
    assert any("stock" in error for error in exc_info.value.errors)


def test_validate_inventory_items_accepts_largest_dynamodb_integer_stock():
    stock = 10**MAX_STOCK_DIGITS - 1
    items = validate_inventory_items([_item(stock=stock)])
    assert items[0].stock == stock


def test_validate_inventory_items_rejects_huge_integer_without_string_conversion_error():
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(stock=10**5000)])
    assert any("stock" in error for error in exc_info.value.errors)


@pytest.mark.parametrize(
    "unit_price",
    [
        "0",
        "0.00",
        "0.004",
        "-1.00",
        0,
        -5,
        True,
        False,
        None,
        "abc",
        "NaN",
        "Infinity",
        float("nan"),
        float("inf"),
        [],
        {},
    ],
)
def test_validate_inventory_items_rejects_invalid_price(unit_price):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(unit_price=unit_price)])
    assert any("unit_price" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("stock", [True, False])
def test_validate_inventory_items_rejects_boolean_stock(stock):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(stock=stock)])
    assert any("stock" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("unit_price", [True, False])
def test_validate_inventory_items_rejects_boolean_price(unit_price):
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([_item(unit_price=unit_price)])
    assert any("unit_price" in error for error in exc_info.value.errors)


def test_validate_inventory_items_aggregates_all_errors():
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items([{"sku": "", "stock": 0, "unit_price": "-1"}])
    errors = exc_info.value.errors
    assert any("sku" in error for error in errors)
    assert any("stock" in error for error in errors)
    assert any("unit_price" in error for error in errors)


def test_validate_inventory_items_enforces_transaction_item_limit():
    assert MAX_INVENTORY_ITEMS == 100
    too_many = [
        _item(sku=f"SKU-{i:03d}", stock=1, unit_price="1.00")
        for i in range(MAX_INVENTORY_ITEMS + 1)
    ]
    with pytest.raises(ValidationError) as exc_info:
        validate_inventory_items(too_many)
    assert any("at most" in error for error in exc_info.value.errors)
