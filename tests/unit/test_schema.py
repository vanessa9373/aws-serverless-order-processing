import pytest

from common.schema import ValidationError, validate_order

VALID_PAYLOAD = {
    "customer_id": "cust-1",
    "items": [{"sku": "SKU-1", "quantity": 2, "unit_price": 10.0}],
    "total": 20.0,
}


def test_valid_order_passes():
    order = validate_order(VALID_PAYLOAD)
    assert order.customer_id == "cust-1"
    assert len(order.items) == 1
    assert order.total == 20.0


def test_missing_customer_id_rejected():
    payload = {**VALID_PAYLOAD, "customer_id": ""}
    with pytest.raises(ValidationError) as exc_info:
        validate_order(payload)
    assert any("customer_id" in e for e in exc_info.value.errors)


def test_empty_items_rejected():
    payload = {**VALID_PAYLOAD, "items": []}
    with pytest.raises(ValidationError) as exc_info:
        validate_order(payload)
    assert any("items" in e for e in exc_info.value.errors)


def test_negative_quantity_rejected():
    payload = {**VALID_PAYLOAD, "items": [{"sku": "SKU-1", "quantity": -1, "unit_price": 10.0}]}
    with pytest.raises(ValidationError) as exc_info:
        validate_order(payload)
    assert any("quantity" in e for e in exc_info.value.errors)


def test_total_mismatch_rejected():
    payload = {**VALID_PAYLOAD, "total": 999.0}
    with pytest.raises(ValidationError) as exc_info:
        validate_order(payload)
    assert any("does not match" in e for e in exc_info.value.errors)


def test_multiple_errors_all_reported():
    payload = {"customer_id": "", "items": [], "total": -5}
    with pytest.raises(ValidationError) as exc_info:
        validate_order(payload)
    assert len(exc_info.value.errors) >= 3


def test_order_id_preserved_when_provided():
    payload = {**VALID_PAYLOAD, "order_id": "existing-id-123"}
    order = validate_order(payload)
    assert order.order_id == "existing-id-123"


def test_order_id_defaults_empty_when_absent():
    order = validate_order(VALID_PAYLOAD)
    assert order.order_id == ""
