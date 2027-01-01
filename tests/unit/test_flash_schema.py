import pytest

from common.schema import (
    MAX_ITEMS_PER_ORDER,
    FlashOrder,
    FlashOrderItem,
    ValidationError,
    validate_flash_order,
)

VALID_SUBJECT = "cust-1"
VALID_FLASH_PAYLOAD = {
    "items": [{"sku": "SKU-1", "quantity": 2}],
}


def test_valid_flash_order_passes():
    order = validate_flash_order(VALID_FLASH_PAYLOAD, VALID_SUBJECT)
    assert isinstance(order, FlashOrder)
    assert order.customer_id == "cust-1"
    assert order.items == [FlashOrderItem(sku="SKU-1", quantity=2)]


@pytest.mark.parametrize("customer_id", [None, "", "   ", 123, "cust-1"])
def test_request_body_customer_id_is_rejected(customer_id):
    payload = {**VALID_FLASH_PAYLOAD, "customer_id": customer_id}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("customer_id" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("verified_subject", [None, "", "   ", 123, " cust-1 ", "cust\n1"])
def test_invalid_verified_subject_rejected(verified_subject):
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(VALID_FLASH_PAYLOAD, verified_subject)
    assert any("subject" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("items", [None, [], "SKU-1", {}])
def test_missing_or_empty_items_rejected(items):
    payload = {**VALID_FLASH_PAYLOAD, "items": items}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("items" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("sku", [None, "", "   ", 123])
def test_invalid_sku_rejected(sku):
    payload = {"items": [{"sku": sku, "quantity": 1}]}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("sku" in error for error in exc_info.value.errors)


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, "2", None])
def test_invalid_quantities_rejected(quantity):
    payload = {"items": [{"sku": "SKU-1", "quantity": quantity}]}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("quantity" in error for error in exc_info.value.errors)


def test_non_object_item_rejected():
    payload = {"items": ["SKU-1"]}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("items[0]" in error for error in exc_info.value.errors)


def test_duplicate_skus_rejected():
    payload = {
        "items": [
            {"sku": "SKU-1", "quantity": 2},
            {"sku": "SKU-1", "quantity": 3},
        ],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("duplicated" in error for error in exc_info.value.errors)


def test_duplicate_skus_rejected_after_whitespace_normalization():
    payload = {
        "items": [
            {"sku": "SKU-1", "quantity": 2},
            {"sku": " SKU-1 ", "quantity": 3},
        ],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("duplicated" in error for error in exc_info.value.errors)


def test_sku_whitespace_is_trimmed():
    payload = {
        "items": [{"sku": " SKU-1 ", "quantity": 2}],
    }
    order = validate_flash_order(payload, VALID_SUBJECT)
    assert order.customer_id == "cust-1"
    assert order.items == [FlashOrderItem(sku="SKU-1", quantity=2)]


def test_non_dict_payload_rejected():
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order([], VALID_SUBJECT)
    assert any("JSON object" in error for error in exc_info.value.errors)


def test_maximum_item_limit_enforced():
    assert MAX_ITEMS_PER_ORDER == 20
    at_limit = {
        "items": [{"sku": f"SKU-{i}", "quantity": 1} for i in range(MAX_ITEMS_PER_ORDER)],
    }
    assert len(validate_flash_order(at_limit, VALID_SUBJECT).items) == MAX_ITEMS_PER_ORDER

    over_limit = {
        "items": [{"sku": f"SKU-{i}", "quantity": 1} for i in range(MAX_ITEMS_PER_ORDER + 1)],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(over_limit, VALID_SUBJECT)
    assert any("at most" in error for error in exc_info.value.errors)


def test_client_supplied_unit_price_rejected():
    payload = {
        "items": [{"sku": "SKU-1", "quantity": 1, "unit_price": "0.01"}],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("unit_price" in error and "must not be supplied" in error for error in exc_info.value.errors)


def test_client_supplied_top_level_unit_price_rejected():
    payload = {**VALID_FLASH_PAYLOAD, "unit_price": "0.01"}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("unit_price" in error for error in exc_info.value.errors)


def test_client_supplied_total_rejected():
    payload = {**VALID_FLASH_PAYLOAD, "total": "0.01"}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any("total" in error and "must not be supplied" in error for error in exc_info.value.errors)


def test_client_supplied_item_total_rejected():
    payload = {
        "items": [{"sku": "SKU-1", "quantity": 1, "total": "0.01"}],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any(
        "items[0].total" in error and "must not be supplied" in error
        for error in exc_info.value.errors
    )


def test_client_supplied_order_id_rejected():
    payload = {**VALID_FLASH_PAYLOAD, "order_id": "client-order-id"}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any(
        "order_id" in error and "must not be supplied" in error
        for error in exc_info.value.errors
    )


def test_client_supplied_item_order_id_rejected():
    payload = {
        "items": [{"sku": "SKU-1", "quantity": 1, "order_id": "client-order-id"}],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any(
        "items[0].order_id" in error and "must not be supplied" in error
        for error in exc_info.value.errors
    )


def test_unknown_top_level_field_rejected():
    payload = {**VALID_FLASH_PAYLOAD, "notes": "please hurry"}
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any(
        "notes" in error and "not a supported field" in error
        for error in exc_info.value.errors
    )


def test_unknown_item_field_rejected():
    payload = {
        "items": [{"sku": "SKU-1", "quantity": 1, "notes": "please hurry"}],
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, VALID_SUBJECT)
    assert any(
        "items[0].notes" in error and "not a supported field" in error
        for error in exc_info.value.errors
    )


def test_all_flash_validation_errors_reported_together():
    payload = {
        "customer_id": "",
        "items": [{"sku": "", "quantity": -1, "unit_price": "1.00"}],
        "total": "1.00",
    }
    with pytest.raises(ValidationError) as exc_info:
        validate_flash_order(payload, "")
    errors = exc_info.value.errors
    assert any("customer_id" in error for error in errors)
    assert any("subject" in error for error in errors)
    assert any("sku" in error for error in errors)
    assert any("quantity" in error for error in errors)
    assert any("unit_price" in error for error in errors)
    assert any("total" in error for error in errors)
