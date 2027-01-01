from decimal import Decimal

import pytest

from common.pricing import (
    calculate_line_total,
    calculate_order_total,
    canonicalize_request,
    price_order,
    request_hash,
    round_currency,
    to_decimal,
)
from common.schema import FlashOrderItem


def test_to_decimal_converts_supported_inputs():
    assert to_decimal("19.99") == Decimal("19.99")
    assert to_decimal(25) == Decimal("25")
    assert to_decimal(Decimal("0.10")) == Decimal("0.10")
    assert to_decimal(19.99) == Decimal("19.99")


@pytest.mark.parametrize("value", [True, False, "not-a-number", "", None])
def test_to_decimal_rejects_invalid_values(value):
    with pytest.raises((TypeError, ValueError)):
        to_decimal(value)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), Decimal("NaN")])
def test_to_decimal_rejects_non_finite_values(value):
    with pytest.raises(ValueError):
        to_decimal(value)


def test_line_total_uses_decimal_arithmetic():
    total = calculate_line_total("19.99", 3)
    assert isinstance(total, Decimal)
    assert total == Decimal("59.97")

    total = calculate_line_total("0.10", 3)
    assert total == Decimal("0.30")


def test_currency_rounding_is_two_decimals_half_up():
    assert round_currency("1.005") == Decimal("1.01")
    assert round_currency("2.675") == Decimal("2.68")
    assert round_currency("2.674") == Decimal("2.67")
    assert round_currency("10") == Decimal("10.00")
    assert calculate_line_total("0.005", 1) == Decimal("0.01")


def test_currency_rounding_rejects_out_of_range_values():
    with pytest.raises(ValueError):
        round_currency(Decimal("1e30"))


def test_line_total_rejects_invalid_quantity_and_negative_price():
    with pytest.raises(ValueError):
        calculate_line_total("10.00", 0)
    with pytest.raises(ValueError):
        calculate_line_total("10.00", True)
    with pytest.raises(ValueError):
        calculate_line_total("-0.01", 1)


def test_order_total_sums_line_totals():
    assert calculate_order_total([Decimal("10.10"), Decimal("20.20"), "0.30"]) == Decimal("30.60")


def test_price_order_uses_authoritative_unit_prices():
    priced = price_order(
        [{"sku": "SKU-1", "quantity": 3}, FlashOrderItem(sku="SKU-2", quantity=2)],
        {"SKU-1": "19.99", "SKU-2": "4.50"},
    )
    assert [item.line_total for item in priced.items] == [Decimal("59.97"), Decimal("9.00")]
    assert priced.items[0].unit_price == Decimal("19.99")
    assert priced.total == Decimal("68.97")


def test_price_order_rejects_missing_sku_price():
    with pytest.raises(ValueError, match="missing unit_price"):
        price_order([{"sku": "UNKNOWN", "quantity": 1}], {"SKU-1": "1.00"})


def test_canonicalize_request_is_key_order_independent_and_compact():
    first = {"customer_id": "cust-1", "items": [{"sku": "SKU-1", "quantity": 2}]}
    second = {"items": [{"quantity": 2, "sku": "SKU-1"}], "customer_id": "cust-1"}
    assert canonicalize_request(first) == '{"customer_id":"cust-1","items":[{"quantity":2,"sku":"SKU-1"}]}'
    assert canonicalize_request(first) == canonicalize_request(second)


def test_request_hash_is_deterministic_and_key_order_independent():
    payload = {"sale_id": "flash-1", "customer_id": "cust-1", "items": [{"sku": "SKU-1", "quantity": 2}]}
    reordered = {"items": [{"quantity": 2, "sku": "SKU-1"}], "customer_id": "cust-1", "sale_id": "flash-1"}

    first_hash = request_hash(payload)
    assert first_hash == request_hash(payload)
    assert first_hash == request_hash(reordered)
    assert len(first_hash) == 64
    assert all(char in "0123456789abcdef" for char in first_hash)


def test_request_hash_golden_vector_with_non_ascii():
    payload = {
        "sale_id": "flash-1",
        "customer_id": "cust-é",
        "items": [{"sku": "SKU-1", "quantity": 2}],
    }
    assert (
        request_hash(payload)
        == "da81a86ef75fd97ea54da3b40088905fdff25bf667e351791fca073b67790bb1"
    )


def test_decimal_canonicalization_does_not_collide_with_strings():
    assert canonicalize_request({"amount": Decimal("1.00")}) == '{"amount":{"$decimal":"1.00"}}'
    assert canonicalize_request({"amount": "1.00"}) == '{"amount":"1.00"}'
    assert request_hash({"amount": Decimal("1.00")}) != request_hash({"amount": "1.00"})


def test_different_payloads_produce_different_hashes():
    payload = {"sale_id": "flash-1", "customer_id": "cust-1", "items": [{"sku": "SKU-1", "quantity": 2}]}
    different_quantity = {**payload, "items": [{"sku": "SKU-1", "quantity": 3}]}
    different_customer = {**payload, "customer_id": "cust-2"}
    different_sale = {**payload, "sale_id": "flash-2"}

    digest = request_hash(payload)
    assert request_hash(different_quantity) != digest
    assert request_hash(different_customer) != digest
    assert request_hash(different_sale) != digest
