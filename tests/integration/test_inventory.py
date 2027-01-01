from __future__ import annotations

import base64
import json
import time
from decimal import Decimal

import pytest
from boto3.dynamodb.conditions import Key

from common.pricing import price_order
from common.schema import ValidationError, validate_flash_order
from handlers import inventory, inventory_admin


def _create_event(sale_id, items):
    return {"operation": "create_inventory", "sale_id": sale_id, "items": items}


def _get_event(sale_id, query_string_parameters=None):
    return {
        "rawPath": f"/sales/{sale_id}/inventory",
        "requestContext": {"http": {"method": "GET"}},
        "pathParameters": {"sale_id": sale_id},
        "queryStringParameters": query_string_parameters,
    }


def _body(response):
    return json.loads(response["body"])


def _items_for_sale(table, sale_id):
    response = table.query(KeyConditionExpression=Key("sale_id").eq(sale_id))
    return response.get("Items", [])


def _create_inventory(sale_id, items):
    response = inventory_admin.lambda_handler(_create_event(sale_id, items), None)
    assert response["statusCode"] == 201, response
    return _body(response)


def test_create_inventory_success(inventory_table):
    before = int(time.time())
    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [{"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"}],
        ),
        None,
    )

    assert response["statusCode"] == 201
    body = _body(response)
    assert body["sale_id"] == "sale-1"
    assert body["count"] == 1
    assert body["items"] == [
        {
            "sku": "PHONE-001",
            "total_stock": 100,
            "available": 100,
            "reserved": 0,
            "unit_price": "20000.00",
        }
    ]

    stored = inventory_table.get_item(
        Key={"sale_id": "sale-1", "sku": "PHONE-001"}
    )["Item"]
    assert stored["sale_id"] == "sale-1"
    assert stored["sku"] == "PHONE-001"
    assert stored["total_stock"] == Decimal("100")
    assert stored["available"] == Decimal("100")
    assert stored["reserved"] == Decimal("0")
    assert isinstance(stored["unit_price"], Decimal)
    assert stored["unit_price"] == Decimal("20000.00")
    assert int(stored["updated_at"]) >= before


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            {
                "version": "2.0",
                "routeKey": "POST /sales/{sale_id}/inventory",
                "rawPath": "/sales/sale-1/inventory",
                "requestContext": {"http": {"method": "POST"}},
                "pathParameters": {"sale_id": "sale-1"},
                "body": json.dumps(
                    {
                        "items": [
                            {
                                "sku": "PHONE-001",
                                "stock": 100,
                                "unit_price": "20000.00",
                            }
                        ]
                    }
                ),
            },
            id="api-gateway-post-route",
        ),
        pytest.param(
            {
                "httpMethod": "POST",
                "path": "/sales/sale-1/inventory",
                "body": json.dumps(
                    {
                        "items": [
                            {
                                "sku": "PHONE-001",
                                "stock": 100,
                                "unit_price": "20000.00",
                            }
                        ]
                    }
                ),
            },
            id="rest-api-post-event",
        ),
    ],
)
def test_admin_handler_rejects_api_gateway_shaped_events(inventory_table, event):
    response = inventory_admin.lambda_handler(event, None)

    assert response["statusCode"] == 403
    assert _body(response) == {"error": "direct_invocation_only"}
    assert inventory_table.scan()["Items"] == []


def test_admin_handler_rejects_unsupported_operation_and_extra_fields(inventory_table):
    unsupported = inventory_admin.lambda_handler(
        {
            "operation": "update_inventory",
            "sale_id": "sale-1",
            "items": [{"sku": "PHONE-001", "stock": 1, "unit_price": "1.00"}],
        },
        None,
    )
    assert unsupported["statusCode"] == 400
    assert "unsupported operation" in _body(unsupported)["errors"]

    extra = inventory_admin.lambda_handler(
        {
            "operation": "create_inventory",
            "sale_id": "sale-1",
            "items": [{"sku": "PHONE-001", "stock": 1, "unit_price": "1.00"}],
            "admin_override": True,
        },
        None,
    )
    assert extra["statusCode"] == 400
    assert any("admin_override" in error for error in _body(extra)["errors"])

    missing_operation = inventory_admin.lambda_handler(
        {"sale_id": "sale-1", "items": []}, None
    )
    assert missing_operation["statusCode"] == 400
    assert inventory_table.scan()["Items"] == []


def test_admin_handler_rejects_oversized_integer_without_string_conversion_error(
    inventory_table,
):
    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [{"sku": "PHONE-001", "stock": 10**5000, "unit_price": "1.00"}],
        ),
        None,
    )

    assert response["statusCode"] == 400
    assert any("stock" in error for error in _body(response)["errors"])
    assert inventory_table.scan()["Items"] == []


def test_read_handler_rejects_direct_create_invocation(inventory_table):
    response = inventory.lambda_handler(_create_event("sale-1", []), None)

    assert response["statusCode"] == 403
    assert _body(response) == {"error": "http_get_only"}
    assert inventory_table.scan()["Items"] == []


def test_create_inventory_multiple_skus(inventory_table):
    body = _create_inventory(
        "sale-1",
        [
            {"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"},
            {"sku": "CASE-001", "stock": 250, "unit_price": "1500.50"},
            {"sku": "CHARGER-001", "stock": 75, "unit_price": "999.00"},
        ],
    )

    assert body["count"] == 3
    assert [item["sku"] for item in body["items"]] == [
        "PHONE-001",
        "CASE-001",
        "CHARGER-001",
    ]
    stored = {item["sku"]: item for item in _items_for_sale(inventory_table, "sale-1")}
    assert set(stored) == {"PHONE-001", "CASE-001", "CHARGER-001"}
    for item in stored.values():
        assert item["available"] == item["total_stock"]
        assert item["reserved"] == Decimal("0")


def test_create_inventory_rejects_duplicate_skus(inventory_table):
    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [
                {"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"},
                {"sku": " PHONE-001 ", "stock": 5, "unit_price": "1.00"},
            ],
        ),
        None,
    )

    assert response["statusCode"] == 400
    assert any("duplicated" in error for error in _body(response)["errors"])
    assert inventory_table.scan()["Items"] == []


def test_create_inventory_existing_conflict_preserves_existing_row(inventory_table):
    _create_inventory(
        "sale-1",
        [{"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"}],
    )
    original = inventory_table.get_item(
        Key={"sale_id": "sale-1", "sku": "PHONE-001"}
    )["Item"]

    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [{"sku": "PHONE-001", "stock": 1, "unit_price": "1.00"}],
        ),
        None,
    )

    assert response["statusCode"] == 409
    body = _body(response)
    assert body["error"] == "inventory_already_exists"
    assert body["sale_id"] == "sale-1"
    assert "PHONE-001" in body.get("skus", [])

    stored = inventory_table.get_item(
        Key={"sale_id": "sale-1", "sku": "PHONE-001"}
    )["Item"]
    assert stored["total_stock"] == Decimal("100")
    assert stored["available"] == Decimal("100")
    assert stored["reserved"] == Decimal("0")
    assert stored["unit_price"] == Decimal("20000.00")
    assert stored["updated_at"] == original["updated_at"]


def test_atomic_multi_item_creation_rolls_back_on_conflict(inventory_table):
    _create_inventory(
        "sale-1",
        [{"sku": "SKU-EXISTING", "stock": 5, "unit_price": "5.00"}],
    )
    original = inventory_table.get_item(
        Key={"sale_id": "sale-1", "sku": "SKU-EXISTING"}
    )["Item"]

    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [
                {"sku": "SKU-NEW", "stock": 10, "unit_price": "10.00"},
                {"sku": "SKU-EXISTING", "stock": 1, "unit_price": "1.00"},
            ],
        ),
        None,
    )

    assert response["statusCode"] == 409
    assert "SKU-EXISTING" in _body(response).get("skus", [])
    new_item = inventory_table.get_item(
        Key={"sale_id": "sale-1", "sku": "SKU-NEW"}
    )
    assert "Item" not in new_item
    stored = inventory_table.get_item(
        Key={"sale_id": "sale-1", "sku": "SKU-EXISTING"}
    )["Item"]
    assert stored["total_stock"] == original["total_stock"] == Decimal("5")
    assert stored["unit_price"] == original["unit_price"] == Decimal("5.00")


@pytest.mark.parametrize("stock", [0, -1, 1.5, "100", True, False, None, 10**38])
def test_create_inventory_rejects_invalid_stock(inventory_table, stock):
    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [{"sku": "PHONE-001", "stock": stock, "unit_price": "20000.00"}],
        ),
        None,
    )

    assert response["statusCode"] == 400
    assert any("stock" in error for error in _body(response)["errors"])
    assert inventory_table.scan()["Items"] == []


@pytest.mark.parametrize(
    "unit_price",
    ["0", "0.00", "0.004", "-1.00", 0, -5, True, False, None, "abc", "NaN", "Infinity"],
)
def test_create_inventory_rejects_invalid_price(inventory_table, unit_price):
    response = inventory_admin.lambda_handler(
        _create_event(
            "sale-1",
            [{"sku": "PHONE-001", "stock": 100, "unit_price": unit_price}],
        ),
        None,
    )

    assert response["statusCode"] == 400
    assert any("unit_price" in error for error in _body(response)["errors"])
    assert inventory_table.scan()["Items"] == []


@pytest.mark.parametrize("sale_id", [None, "", "   ", 123])
def test_create_inventory_rejects_missing_or_invalid_sale_id(inventory_table, sale_id):
    event = {
        "operation": "create_inventory",
        "items": [{"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"}],
    }
    if sale_id is not None:
        event["sale_id"] = sale_id

    response = inventory_admin.lambda_handler(event, None)

    assert response["statusCode"] == 400
    assert any("sale_id" in error for error in _body(response)["errors"])
    assert inventory_table.scan()["Items"] == []


@pytest.mark.parametrize("sku", [None, "", "   ", 123])
def test_create_inventory_rejects_missing_or_invalid_sku(inventory_table, sku):
    item = {"stock": 100, "unit_price": "20000.00"}
    if sku is not None:
        item["sku"] = sku

    response = inventory_admin.lambda_handler(_create_event("sale-1", [item]), None)

    assert response["statusCode"] == 400
    assert any("sku" in error for error in _body(response)["errors"])
    assert inventory_table.scan()["Items"] == []


def test_create_inventory_preserves_decimal_prices(inventory_table):
    body = _create_inventory(
        "sale-1",
        [
            {"sku": "PHONE-001", "stock": 1, "unit_price": "20000.00"},
            {"sku": "CABLE-001", "stock": 2, "unit_price": "19.99"},
        ],
    )

    prices = {item["sku"]: item["unit_price"] for item in body["items"]}
    assert prices == {"PHONE-001": "20000.00", "CABLE-001": "19.99"}

    for sku, expected in (("PHONE-001", Decimal("20000.00")), ("CABLE-001", Decimal("19.99"))):
        stored = inventory_table.get_item(
            Key={"sale_id": "sale-1", "sku": sku}
        )["Item"]
        assert isinstance(stored["unit_price"], Decimal)
        assert stored["unit_price"] == expected


def test_get_inventory_returns_all_fields(inventory_table):
    _create_inventory(
        "sale-1",
        [
            {"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"},
            {"sku": "CASE-001", "stock": 40, "unit_price": "1500.50"},
        ],
    )

    response = inventory.lambda_handler(_get_event("sale-1"), None)

    assert response["statusCode"] == 200
    assert _body(response) == {
        "sale_id": "sale-1",
        "items": [
            {
                "sku": "CASE-001",
                "total_stock": 40,
                "available": 40,
                "reserved": 0,
                "unit_price": "1500.50",
            },
            {
                "sku": "PHONE-001",
                "total_stock": 100,
                "available": 100,
                "reserved": 0,
                "unit_price": "20000.00",
            },
        ],
    }


def test_get_inventory_unknown_sale_returns_404(inventory_table):
    response = inventory.lambda_handler(_get_event("missing-sale"), None)

    assert response["statusCode"] == 404
    assert _body(response) == {
        "error": "inventory_not_found",
        "sale_id": "missing-sale",
    }


def test_get_inventory_supports_raw_path_only_event(inventory_table):
    _create_inventory(
        "sale-1",
        [{"sku": "PHONE-001", "stock": 10, "unit_price": "20000.00"}],
    )
    event = {
        "rawPath": "/sales/sale-1/inventory",
        "requestContext": {"http": {"method": "GET"}},
    }

    response = inventory.lambda_handler(event, None)

    assert response["statusCode"] == 200
    assert _body(response)["sale_id"] == "sale-1"


def test_get_inventory_rejects_oversized_sale_id(inventory_table):
    response = inventory.lambda_handler(_get_event("s" * 2049), None)

    assert response["statusCode"] == 400
    assert any("at most" in error for error in _body(response)["errors"])


def test_get_inventory_pagination(inventory_table):
    _create_inventory(
        "sale-1",
        [
            {"sku": f"SKU-{i}", "stock": i, "unit_price": "1.00"}
            for i in range(1, 6)
        ],
    )

    first = inventory.lambda_handler(
        _get_event("sale-1", {"limit": "2"}), None
    )
    assert first["statusCode"] == 200
    first_body = _body(first)
    assert [item["sku"] for item in first_body["items"]] == ["SKU-1", "SKU-2"]
    assert "next_token" in first_body
    assert "=" not in first_body["next_token"]

    second = inventory.lambda_handler(
        _get_event(
            "sale-1",
            {"limit": "2", "next_token": first_body["next_token"]},
        ),
        None,
    )
    assert second["statusCode"] == 200
    second_body = _body(second)
    assert [item["sku"] for item in second_body["items"]] == ["SKU-3", "SKU-4"]
    assert "next_token" in second_body

    third = inventory.lambda_handler(
        _get_event(
            "sale-1",
            {"limit": "2", "next_token": second_body["next_token"]},
        ),
        None,
    )
    assert third["statusCode"] == 200
    third_body = _body(third)
    assert [item["sku"] for item in third_body["items"]] == ["SKU-5"]
    assert "next_token" not in third_body


def test_get_inventory_rejects_invalid_pagination_parameters(inventory_table):
    _create_inventory(
        "sale-1",
        [
            {"sku": "SKU-1", "stock": 1, "unit_price": "1.00"},
            {"sku": "SKU-2", "stock": 1, "unit_price": "1.00"},
        ],
    )
    _create_inventory(
        "sale-2",
        [{"sku": "OTHER-1", "stock": 1, "unit_price": "1.00"}],
    )

    for query in (
        {"limit": "0"},
        {"limit": "101"},
        {"limit": "not-a-number"},
        {"next_token": "not-valid-base64"},
    ):
        response = inventory.lambda_handler(_get_event("sale-1", query), None)
        assert response["statusCode"] == 400

    token_response = inventory.lambda_handler(
        _get_event("sale-1", {"limit": "1"}), None
    )
    token = _body(token_response)["next_token"]
    wrong_sale = inventory.lambda_handler(
        _get_event("sale-2", {"next_token": token}), None
    )
    assert wrong_sale["statusCode"] == 400
    assert any("does not belong" in error for error in _body(wrong_sale)["errors"])

    malformed = base64.urlsafe_b64encode(
        json.dumps({"sale_id": "sale-1", "sku": ""}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    malformed_response = inventory.lambda_handler(
        _get_event("sale-1", {"next_token": malformed}), None
    )
    assert malformed_response["statusCode"] == 400


@pytest.mark.parametrize("method", ["PUT", "POST", "PATCH", "DELETE"])
def test_http_write_methods_are_rejected(inventory_table, method):
    event = {
        "rawPath": "/sales/sale-1/inventory",
        "requestContext": {"http": {"method": method}},
        "pathParameters": {"sale_id": "sale-1"},
        "body": json.dumps(
            {"items": [{"sku": "PHONE-001", "stock": 100, "unit_price": "20000.00"}]}
        ),
    }

    response = inventory.lambda_handler(event, None)

    assert response["statusCode"] == 405
    assert inventory_table.scan()["Items"] == []


def test_inventory_prices_integrate_with_pricing_helpers(inventory_table):
    _create_inventory(
        "sale-1",
        [
            {"sku": "PHONE-001", "stock": 10, "unit_price": "599.99"},
            {"sku": "CASE-001", "stock": 20, "unit_price": "4.50"},
        ],
    )

    prices = inventory.get_unit_prices("sale-1", ["PHONE-001", " CASE-001 "])
    assert prices == {
        "PHONE-001": Decimal("599.99"),
        "CASE-001": Decimal("4.50"),
    }

    flash_order = validate_flash_order(
        {
            "items": [
                {"sku": "PHONE-001", "quantity": 2},
                {"sku": "CASE-001", "quantity": 3},
            ],
        },
        "cust-1",
    )
    priced = price_order(flash_order.items, prices)
    assert [item.line_total for item in priced.items] == [
        Decimal("1199.98"),
        Decimal("13.50"),
    ]
    assert priced.total == Decimal("1213.48")

    with pytest.raises(inventory.InventoryNotFoundError) as exc_info:
        inventory.get_unit_prices("sale-1", ["UNKNOWN-SKU"])
    assert exc_info.value.missing_skus == ["UNKNOWN-SKU"]

    with pytest.raises(inventory.InventoryNotFoundError):
        inventory.get_unit_prices("unknown-sale", ["PHONE-001"])

    with pytest.raises(ValidationError):
        inventory.get_unit_prices("sale-1", "PHONE-001")
