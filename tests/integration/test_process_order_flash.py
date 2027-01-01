"""Phase 5 integration tests for flash-sale order processing.

Uses moto-backed DynamoDB/SQS/SNS resources and synthetic SQS/SNS events
matching the real payloads produced by ``place_order`` and
``outbox_publisher``. Covers atomic reservations, overselling protection,
idempotency, price-change rejection, retryable failures, malformed messages,
notification transitions, and legacy regression.
"""
from __future__ import annotations

import json
import time
from decimal import ROUND_HALF_UP, Decimal

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from handlers import notify, outbox_publisher, place_order, process_order

SALE_ID = "sale-1"


def _money(value: str) -> Decimal:
    return Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _line_total(unit_price: Decimal, quantity: int) -> Decimal:
    return (unit_price * quantity).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _flash_payload(
    order_id: str = "order-1",
    *,
    sale_id: str = SALE_ID,
    customer_id: str = "C001",
    items=None,
    correlation_id: str = "corr-flash",
) -> dict:
    item_specs = items if items is not None else [("PHONE-001", 2, "20.00")]
    payload_items = []
    total = Decimal("0.00")
    for sku, quantity, unit_price in item_specs:
        price = _money(unit_price)
        line_total = _line_total(price, quantity)
        total += line_total
        payload_items.append(
            {
                "sku": sku,
                "quantity": quantity,
                "unit_price": format(price, "f"),
                "line_total": format(line_total, "f"),
            }
        )
    return {
        "order_id": order_id,
        "sale_id": sale_id,
        "customer_id": customer_id,
        "items": payload_items,
        "total": format(total, "f"),
        "correlation_id": correlation_id,
        "request_hash": "a" * 64,
        "idempotency_key": f"idem-{order_id}",
    }


def _order_item(
    order_id: str = "order-1",
    *,
    sale_id: str = SALE_ID,
    customer_id: str = "C001",
    items=None,
    status: str = "queued",
    correlation_id: str = "corr-flash",
    updated_at: int = 1000,
    **extra,
) -> dict:
    item_specs = items if items is not None else [("PHONE-001", 2, "20.00")]
    stored_items = []
    total = Decimal("0.00")
    for sku, quantity, unit_price in item_specs:
        price = _money(unit_price)
        line_total = _line_total(price, quantity)
        total += line_total
        stored_items.append(
            {
                "sku": sku,
                "quantity": Decimal(quantity),
                "unit_price": price,
                "line_total": line_total,
            }
        )
    order = {
        "order_id": order_id,
        "sale_id": sale_id,
        "customer_id": customer_id,
        "items": stored_items,
        "total": total,
        "correlation_id": correlation_id,
        "request_hash": "a" * 64,
        "idempotency_key": f"idem-{order_id}",
        "status": status,
        "created_at": 1000,
        "updated_at": updated_at,
    }
    order.update(extra)
    return order


def _put_inventory(
    table,
    sku: str,
    *,
    sale_id: str = SALE_ID,
    available: int = 10,
    reserved: int = 0,
    unit_price: str = "20.00",
    updated_at: int = 1000,
    total_stock: int | None = None,
) -> None:
    table.put_item(
        Item={
            "sale_id": sale_id,
            "sku": sku,
            "total_stock": Decimal(
                total_stock if total_stock is not None else available + reserved
            ),
            "available": Decimal(available),
            "reserved": Decimal(reserved),
            "unit_price": _money(unit_price),
            "updated_at": updated_at,
        }
    )


def _sqs_event(*messages: tuple[str, dict | str]) -> dict:
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": body if isinstance(body, str) else json.dumps(body),
                "receiptHandle": f"receipt-{message_id}",
            }
            for message_id, body in messages
        ]
    }


def _get_order(table, order_id: str) -> dict | None:
    return table.get_item(Key={"order_id": order_id}, ConsistentRead=True).get("Item")


def _get_inventory(table, sku: str, *, sale_id: str = SALE_ID) -> dict | None:
    return table.get_item(
        Key={"sale_id": sale_id, "sku": sku},
        ConsistentRead=True,
    ).get("Item")


def _assert_inventory_unchanged(table, sku: str, expected: dict) -> None:
    item = _get_inventory(table, sku)
    assert item is not None
    assert item["available"] == Decimal(expected["available"])
    assert item["reserved"] == Decimal(expected["reserved"])
    assert item["updated_at"] == expected["updated_at"]


def _receive_messages(sqs, queue_url: str) -> list[dict]:
    response = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    )
    return response.get("Messages", [])


# ---------------------------------------------------------------------------
# A. Atomic reservation
# ---------------------------------------------------------------------------


def test_flash_order_confirms_and_reserves_inventory_atomically(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(
        inventory,
        "PHONE-001",
        available=10,
        reserved=2,
        unit_price="20000.00",
        updated_at=111,
    )
    _put_inventory(
        inventory,
        "CASE-001",
        available=5,
        reserved=0,
        unit_price="1500.50",
        updated_at=222,
    )
    orders.put_item(
        Item=_order_item(
            "order-1",
            items=[("PHONE-001", 2, "20000.00"), ("CASE-001", 1, "1500.50")],
        )
    )
    payload = _flash_payload(
        "order-1",
        items=[("PHONE-001", 2, "20000.00"), ("CASE-001", 1, "1500.50")],
    )
    before = int(time.time())

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)
    after = int(time.time())

    assert result == {"batchItemFailures": []}
    order = _get_order(orders, "order-1")
    assert order["status"] == "confirmed"
    assert "failure_reason" not in order
    assert order["customer_id"] == "C001"
    assert order["sale_id"] == SALE_ID
    assert order["correlation_id"] == "corr-flash"
    assert before <= int(order["updated_at"]) <= after

    phone = _get_inventory(inventory, "PHONE-001")
    assert phone["available"] == Decimal("8")
    assert phone["reserved"] == Decimal("4")
    assert phone["total_stock"] == Decimal("12")
    assert phone["unit_price"] == Decimal("20000.00")
    assert phone["updated_at"] == order["updated_at"]
    assert int(phone["updated_at"]) > 111

    case = _get_inventory(inventory, "CASE-001")
    assert case["available"] == Decimal("4")
    assert case["reserved"] == Decimal("1")
    assert case["total_stock"] == Decimal("5")
    assert case["unit_price"] == Decimal("1500.50")
    assert case["updated_at"] == order["updated_at"]
    assert int(case["updated_at"]) > 222


def test_inventory_reservation_boundary_allows_exact_available_quantity(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=2, reserved=3, updated_at=100)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 2, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 2, "20.00")])

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    assert _get_order(orders, "order-1")["status"] == "confirmed"
    phone = _get_inventory(inventory, "PHONE-001")
    assert phone["available"] == Decimal("0")
    assert phone["reserved"] == Decimal("5")


# ---------------------------------------------------------------------------
# B. Overselling protection and terminal rejections
# ---------------------------------------------------------------------------


def test_out_of_stock_rejects_without_partially_reserving_other_skus(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(
        inventory,
        "PHONE-001",
        available=10,
        reserved=0,
        unit_price="20.00",
        updated_at=111,
    )
    _put_inventory(
        inventory,
        "CASE-001",
        available=1,
        reserved=0,
        unit_price="15.00",
        updated_at=222,
    )
    orders.put_item(
        Item=_order_item(
            "order-1",
            items=[("PHONE-001", 2, "20.00"), ("CASE-001", 2, "15.00")],
        )
    )
    payload = _flash_payload(
        "order-1",
        items=[("PHONE-001", 2, "20.00"), ("CASE-001", 2, "15.00")],
    )

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    order = _get_order(orders, "order-1")
    assert order["status"] == "rejected_out_of_stock"
    assert order["failure_reason"] == "out_of_stock"
    assert order["correlation_id"] == "corr-flash"
    assert int(order["updated_at"]) > 1000
    # The first SKU had enough stock, but the multi-SKU transaction must not
    # partially reserve it when the second SKU is out of stock.
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 10, "reserved": 0, "updated_at": 111},
    )
    _assert_inventory_unchanged(
        inventory,
        "CASE-001",
        {"available": 1, "reserved": 0, "updated_at": 222},
    )


def test_competing_orders_for_last_unit_cannot_oversell(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=1, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    orders.put_item(Item=_order_item("order-2", items=[("PHONE-001", 1, "20.00")]))
    payload_1 = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])
    payload_2 = _flash_payload("order-2", items=[("PHONE-001", 1, "20.00")])

    result = process_order.lambda_handler(
        _sqs_event(("msg-1", payload_1), ("msg-2", payload_2)),
        None,
    )

    assert result == {"batchItemFailures": []}
    first = _get_order(orders, "order-1")
    second = _get_order(orders, "order-2")
    assert first["status"] == "confirmed"
    assert second["status"] == "rejected_out_of_stock"
    assert second["failure_reason"] == "out_of_stock"
    phone = _get_inventory(inventory, "PHONE-001")
    assert phone["available"] == Decimal("0")
    assert phone["reserved"] == Decimal("1")


def test_out_of_stock_rejection_is_acknowledged_and_not_sent_to_dlq(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    sqs = aws_pipeline["sqs"]
    _put_inventory(inventory, "PHONE-001", available=0, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])
    sqs.send_message(
        QueueUrl=aws_pipeline["main_queue_url"],
        MessageBody=json.dumps(payload),
    )

    messages = _receive_messages(sqs, aws_pipeline["main_queue_url"])
    assert len(messages) == 1
    result = process_order.lambda_handler(
        _sqs_event((messages[0]["MessageId"], messages[0]["Body"])),
        None,
    )

    assert result == {"batchItemFailures": []}
    # Simulate Lambda's event source mapping deleting an acknowledged message.
    sqs.delete_message(
        QueueUrl=aws_pipeline["main_queue_url"],
        ReceiptHandle=messages[0]["ReceiptHandle"],
    )
    assert _receive_messages(sqs, aws_pipeline["main_queue_url"]) == []
    assert _receive_messages(sqs, aws_pipeline["dlq_url"]) == []
    order = _get_order(orders, "order-1")
    assert order["status"] == "rejected_out_of_stock"
    assert order["failure_reason"] == "out_of_stock"


def test_missing_inventory_row_rejects_out_of_stock_without_inventory_write(
    aws_pipeline,
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    order = _get_order(orders, "order-1")
    assert order["status"] == "rejected_out_of_stock"
    assert order["failure_reason"] == "out_of_stock"
    assert _get_inventory(inventory, "PHONE-001") is None


def test_restock_before_classification_retries_then_confirms(aws_pipeline, monkeypatch):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=0, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])
    real_classify = process_order._classify_inventory_failure

    def restock_before_classification(message, failed_indexes, inventory_table):
        # Stock arrives between the transaction cancellation and the
        # strongly consistent read used to attribute the failure.
        inventory_table.update_item(
            Key={"sale_id": SALE_ID, "sku": "PHONE-001"},
            UpdateExpression="SET #available = :available, updated_at = :updated_at",
            ExpressionAttributeNames={"#available": "available"},
            ExpressionAttributeValues={":available": Decimal("1"), ":updated_at": 999},
        )
        return real_classify(message, failed_indexes, inventory_table)

    monkeypatch.setattr(
        process_order,
        "_classify_inventory_failure",
        restock_before_classification,
    )

    first = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert first == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    order = _get_order(orders, "order-1")
    assert order["status"] == "queued"
    assert "failure_reason" not in order
    row = _get_inventory(inventory, "PHONE-001")
    assert row["available"] == Decimal("1")
    assert row["reserved"] == Decimal("0")
    assert row["updated_at"] == 999

    monkeypatch.setattr(process_order, "_classify_inventory_failure", real_classify)
    second = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert second == {"batchItemFailures": []}
    assert _get_order(orders, "order-1")["status"] == "confirmed"
    row = _get_inventory(inventory, "PHONE-001")
    assert row["available"] == Decimal("0")
    assert row["reserved"] == Decimal("1")


def test_finalized_order_noop_even_when_inventory_would_now_reject(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(
        inventory,
        "PHONE-001",
        available=0,
        reserved=2,
        unit_price="99.00",
        updated_at=111,
    )
    existing = _order_item(
        "order-1",
        items=[("PHONE-001", 2, "20.00")],
        status="confirmed",
        updated_at=2000,
    )
    orders.put_item(Item=existing)
    payload = _flash_payload("order-1", items=[("PHONE-001", 2, "20.00")])

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    assert _get_order(orders, "order-1") == existing
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 0, "reserved": 2, "updated_at": 111},
    )


def test_already_rejected_order_is_not_reopened_by_duplicate_after_restock(
    aws_pipeline,
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=0, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])

    first = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)
    assert first == {"batchItemFailures": []}
    rejected = _get_order(orders, "order-1")
    assert rejected["status"] == "rejected_out_of_stock"

    # Stock arrives later, but the order is already terminal: replay is a no-op.
    inventory.update_item(
        Key={"sale_id": SALE_ID, "sku": "PHONE-001"},
        UpdateExpression="SET available = :available, updated_at = :updated_at",
        ExpressionAttributeValues={":available": Decimal("5"), ":updated_at": 999},
    )
    replay = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert replay == {"batchItemFailures": []}
    assert _get_order(orders, "order-1") == rejected
    phone = _get_inventory(inventory, "PHONE-001")
    assert phone["available"] == Decimal("5")
    assert phone["reserved"] == Decimal("0")
    assert phone["updated_at"] == 999


# ---------------------------------------------------------------------------
# C. Idempotency / duplicate protection
# ---------------------------------------------------------------------------


def test_duplicate_flash_messages_reserve_inventory_once(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=5, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 2, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 2, "20.00")])

    first = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)
    assert first == {"batchItemFailures": []}
    confirmed_order = _get_order(orders, "order-1")
    assert confirmed_order["status"] == "confirmed"
    phone_after_first = _get_inventory(inventory, "PHONE-001")
    assert phone_after_first["available"] == Decimal("3")
    assert phone_after_first["reserved"] == Decimal("2")

    replay = process_order.lambda_handler(
        _sqs_event(("msg-1", payload), ("msg-2", payload)),
        None,
    )

    assert replay == {"batchItemFailures": []}
    assert _get_order(orders, "order-1") == confirmed_order
    phone_after_replay = _get_inventory(inventory, "PHONE-001")
    assert phone_after_replay["available"] == Decimal("3")
    assert phone_after_replay["reserved"] == Decimal("2")
    assert phone_after_replay["updated_at"] == phone_after_first["updated_at"]


@pytest.mark.parametrize(
    "final_status",
    ["confirmed", "rejected_out_of_stock", "rejected_price_changed"],
)
def test_already_finalized_orders_are_idempotent_noops(aws_pipeline, final_status):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=10, reserved=0, updated_at=111)
    extra = {"failure_reason": "out_of_stock"} if final_status.startswith("rejected") else {}
    existing = _order_item(
        "order-1",
        items=[("PHONE-001", 1, "20.00")],
        status=final_status,
        updated_at=2000,
        **extra,
    )
    orders.put_item(Item=existing)
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    assert _get_order(orders, "order-1") == existing
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 10, "reserved": 0, "updated_at": 111},
    )


def test_rejection_update_condition_failure_after_concurrent_finalization_is_noop(
    aws_pipeline, monkeypatch
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=0, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])

    real_classify = process_order._classify_inventory_failure

    def race_finalize_before_rejection(message, failed_indexes, inventory_table):
        status = real_classify(message, failed_indexes, inventory_table)
        # Simulate another duplicate/consumer confirming the order between
        # our transaction cancellation and the rejection update.
        orders.update_item(
            Key={"order_id": message.order_id},
            UpdateExpression="SET #status = :status, updated_at = :updated_at",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":status": "confirmed", ":updated_at": 3000},
        )
        return status

    monkeypatch.setattr(
        process_order,
        "_classify_inventory_failure",
        race_finalize_before_rejection,
    )

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    order = _get_order(orders, "order-1")
    assert order["status"] == "confirmed"
    assert order["updated_at"] == 3000
    assert "failure_reason" not in order
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 0, "reserved": 0, "updated_at": 111},
    )


# ---------------------------------------------------------------------------
# D. Pricing and message validation
# ---------------------------------------------------------------------------


def test_price_change_rejects_without_modifying_inventory(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(
        inventory,
        "PHONE-001",
        available=5,
        reserved=1,
        unit_price="120.00",
        updated_at=111,
    )
    _put_inventory(
        inventory,
        "CASE-001",
        available=5,
        reserved=0,
        unit_price="10.00",
        updated_at=222,
    )
    orders.put_item(
        Item=_order_item(
            "order-1",
            items=[("PHONE-001", 2, "100.00"), ("CASE-001", 1, "10.00")],
        )
    )
    payload = _flash_payload(
        "order-1",
        items=[("PHONE-001", 2, "100.00"), ("CASE-001", 1, "10.00")],
    )

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": []}
    order = _get_order(orders, "order-1")
    assert order["status"] == "rejected_price_changed"
    assert order["failure_reason"] == "price_changed"
    assert order["total"] == Decimal("210.00")
    assert order["items"][0]["unit_price"] == Decimal("100.00")
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 5, "reserved": 1, "updated_at": 111},
    )
    _assert_inventory_unchanged(
        inventory,
        "CASE-001",
        {"available": 5, "reserved": 0, "updated_at": 222},
    )


def _valid_payload() -> dict:
    return _flash_payload("order-1", items=[("PHONE-001", 2, "20.00")])


def _mutated(mutator) -> dict:
    payload = _valid_payload()
    mutator(payload)
    return payload


def _drop_key(key):
    def mutate(payload):
        payload.pop(key)

    return mutate


def _set_item_field(field, value):
    def mutate(payload):
        payload["items"][0][field] = value

    return mutate


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(_mutated(_drop_key("sale_id")), id="missing-sale-id"),
        pytest.param(_mutated(_drop_key("order_id")), id="missing-order-id"),
        pytest.param(_mutated(_drop_key("customer_id")), id="missing-customer-id"),
        pytest.param(_mutated(_drop_key("items")), id="missing-items"),
        pytest.param(_mutated(_drop_key("total")), id="missing-total"),
        pytest.param(
            _mutated(lambda p: p.__setitem__("items", [])),
            id="empty-items",
        ),
        pytest.param(
            _mutated(
                lambda p: p.__setitem__(
                    "items",
                    [
                        {"sku": "SKU-1", "quantity": 1, "unit_price": "1.00", "line_total": "1.00"}
                        for _ in range(21)
                    ],
                )
            ),
            id="too-many-items",
        ),
        pytest.param(
            _mutated(
                lambda p: p.__setitem__(
                    "items",
                    [
                        {
                            "sku": "PHONE-001",
                            "quantity": 1,
                            "unit_price": "20.00",
                            "line_total": "20.00",
                        },
                        {
                            "sku": "PHONE-001",
                            "quantity": 1,
                            "unit_price": "20.00",
                            "line_total": "20.00",
                        },
                    ],
                )
            ),
            id="duplicate-sku",
        ),
        pytest.param(_mutated(_set_item_field("quantity", 0)), id="zero-quantity"),
        pytest.param(_mutated(_set_item_field("quantity", True)), id="bool-quantity"),
        pytest.param(_mutated(_set_item_field("quantity", "2")), id="string-quantity"),
        pytest.param(_mutated(_set_item_field("unit_price", 20.0)), id="numeric-unit-price"),
        pytest.param(_mutated(_set_item_field("unit_price", "-1.00")), id="negative-price"),
        pytest.param(_mutated(_set_item_field("unit_price", "20.001")), id="too-many-decimals"),
        pytest.param(
            _mutated(_set_item_field("unit_price", "20.000")),
            id="extra-trailing-decimal-zeros",
        ),
        pytest.param(
            _mutated(_set_item_field("unit_price", "2e1")),
            id="scientific-notation-price",
        ),
        pytest.param(_mutated(_set_item_field("unit_price", "NaN")), id="non-finite-price"),
        pytest.param(_mutated(_set_item_field("line_total", "39.99")), id="line-total-mismatch"),
        pytest.param(_mutated(lambda p: p.__setitem__("total", "41.00")), id="total-mismatch"),
        pytest.param(_mutated(lambda p: p.__setitem__("total", 40.0)), id="numeric-total"),
        pytest.param(
            _mutated(lambda p: p.__setitem__("correlation_id", "")),
            id="blank-correlation-id",
        ),
        pytest.param(
            _mutated(lambda p: p.__setitem__("request_hash", "")),
            id="blank-request-hash",
        ),
        pytest.param(
            _mutated(lambda p: p.__setitem__("idempotency_key", 123)),
            id="numeric-idempotency-key",
        ),
        pytest.param(
            _mutated(lambda p: p.__setitem__("unexpected", True)),
            id="unknown-top-level-field",
        ),
        pytest.param(
            _mutated(lambda p: p["items"][0].__setitem__("unexpected", True)),
            id="unknown-item-field",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "customer_id": "C001",
                "items": [
                    {
                        "sku": "PHONE-001",
                        "quantity": 2,
                        "unit_price": "20.00",
                    }
                ],
                "total": "40.00",
                "correlation_id": "corr-flash",
            },
            id="damaged-flash-with-string-total-no-markers",
        ),
    ],
)
def test_malformed_flash_messages_fail_retryably_and_never_fall_back_to_legacy(
    aws_pipeline, payload
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=10, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 2, "20.00")]))

    result = process_order.lambda_handler(_sqs_event(("msg-malformed", payload)), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-malformed"}]}
    order = _get_order(orders, "order-1")
    assert order["status"] == "queued"
    assert "failure_reason" not in order
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 10, "reserved": 0, "updated_at": 111},
    )


def test_malformed_flash_message_retries_then_redrives_to_dlq_without_legacy_write(
    aws_pipeline,
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    sqs = aws_pipeline["sqs"]
    _put_inventory(inventory, "PHONE-001", available=10, reserved=0, updated_at=111)
    malformed_flash = {
        "order_id": "order-1",
        "sale_id": SALE_ID,
        "customer_id": "C001",
        "items": [
            {
                "sku": "PHONE-001",
                "quantity": 2,
                "unit_price": "20.00",
            }
        ],
        "total": "40.00",
        "correlation_id": "corr-bad",
    }
    sqs.send_message(
        QueueUrl=aws_pipeline["main_queue_url"],
        MessageBody=json.dumps(malformed_flash),
    )

    for attempt in range(1, 3):
        messages = _receive_messages(sqs, aws_pipeline["main_queue_url"])
        assert len(messages) == 1, f"expected message on attempt {attempt}"
        result = process_order.lambda_handler(
            _sqs_event((messages[0]["MessageId"], messages[0]["Body"])),
            None,
        )
        assert result == {
            "batchItemFailures": [{"itemIdentifier": messages[0]["MessageId"]}]
        }
        assert _get_order(orders, "order-1") is None
        assert _get_inventory(inventory, "PHONE-001")["available"] == Decimal("10")
        time.sleep(1.2)

    assert _receive_messages(sqs, aws_pipeline["main_queue_url"]) == []
    dlq_messages = _receive_messages(sqs, aws_pipeline["dlq_url"])
    assert len(dlq_messages) == 1
    assert json.loads(dlq_messages[0]["Body"])["order_id"] == "order-1"
    assert _get_order(orders, "order-1") is None


# ---------------------------------------------------------------------------
# E. Retryable failure handling / batch contract
# ---------------------------------------------------------------------------


class _FailingTransactionClient:
    def __init__(self, error: Exception):
        self._error = error
        self.calls = 0

    def transact_write_items(self, **kwargs):
        self.calls += 1
        raise self._error


def _transaction_canceled(reasons: list[dict]) -> ClientError:
    return ClientError(
        {
            "Error": {
                "Code": "TransactionCanceledException",
                "Message": "Transaction cancelled",
            },
            "CancellationReasons": reasons,
        },
        "TransactWriteItems",
    )


def test_transaction_conflict_cancellation_is_retryable(aws_pipeline, monkeypatch):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=10, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])
    client = _FailingTransactionClient(
        _transaction_canceled(
            [{"Code": "TransactionConflict"}, {"Code": "None"}]
        )
    )
    monkeypatch.setattr(process_order, "_client", lambda: client)

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    assert client.calls == 1
    assert _get_order(orders, "order-1")["status"] == "queued"
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 10, "reserved": 0, "updated_at": 111},
    )


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            ClientError(
                {
                    "Error": {
                        "Code": "ProvisionedThroughputExceededException",
                        "Message": "throttled",
                    }
                },
                "TransactWriteItems",
            ),
            id="dynamodb-throttling",
        ),
        pytest.param(
            ClientError(
                {
                    "Error": {
                        "Code": "InternalServerError",
                        "Message": "temporary AWS failure",
                    }
                },
                "TransactWriteItems",
            ),
            id="temporary-aws-error",
        ),
        pytest.param(RuntimeError("unexpected processing bug"), id="unexpected-error"),
    ],
)
def test_transient_and_unexpected_errors_retry_without_rejecting_order(
    aws_pipeline, monkeypatch, error
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=10, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])
    monkeypatch.setattr(
        process_order,
        "_client",
        lambda: _FailingTransactionClient(error),
    )

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    order = _get_order(orders, "order-1")
    assert order["status"] == "queued"
    assert "failure_reason" not in order
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 10, "reserved": 0, "updated_at": 111},
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("available", "0"),
        ("available", "10"),
        ("unit_price", "20.00"),
    ],
)
def test_string_typed_inventory_attributes_are_retryable_not_terminal(
    aws_pipeline, field, value
):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    item = {
        "sale_id": SALE_ID,
        "sku": "PHONE-001",
        "total_stock": Decimal("10"),
        "available": Decimal("10"),
        "reserved": Decimal("0"),
        "unit_price": Decimal("20.00"),
        "updated_at": 111,
    }
    item[field] = value
    inventory.put_item(Item=item)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    order = _get_order(orders, "order-1")
    assert order["status"] == "queued"
    assert "failure_reason" not in order
    row = _get_inventory(inventory, "PHONE-001")
    assert row[field] == value
    assert row["reserved"] == Decimal("0")


def test_unexpected_inventory_shape_is_retryable_not_out_of_stock(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    # Condition fails because available is missing; the post-cancel consistent
    # read cannot classify this as a known stock/price terminal outcome.
    inventory.put_item(
        Item={
            "sale_id": SALE_ID,
            "sku": "PHONE-001",
            "total_stock": Decimal("10"),
            "reserved": Decimal("0"),
            "unit_price": Decimal("20.00"),
            "updated_at": 111,
        }
    )
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])

    result = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    order = _get_order(orders, "order-1")
    assert order["status"] == "queued"
    assert "failure_reason" not in order
    assert _get_inventory(inventory, "PHONE-001")["reserved"] == Decimal("0")


class _SelectiveFailureClient:
    def __init__(self, failing_order_id: str):
        self._real = boto3.client("dynamodb", region_name="us-east-1")
        self._failing_order_id = failing_order_id

    def transact_write_items(self, **kwargs):
        for entry in kwargs["TransactItems"]:
            update = entry.get("Update", {})
            key = update.get("Key", {})
            if (
                update.get("TableName") == "orders"
                and key.get("order_id", {}).get("S") == self._failing_order_id
            ):
                raise ClientError(
                    {
                        "Error": {
                            "Code": "ProvisionedThroughputExceededException",
                            "Message": "throttled",
                        }
                    },
                    "TransactWriteItems",
                )
        return self._real.transact_write_items(**kwargs)


def test_partial_batch_failure_reports_only_failed_message_ids(aws_pipeline, monkeypatch):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=10, reserved=0, updated_at=111)
    for order_id in ("order-a", "order-b", "order-c"):
        orders.put_item(Item=_order_item(order_id, items=[("PHONE-001", 1, "20.00")]))
    payload_a = _flash_payload("order-a", items=[("PHONE-001", 1, "20.00")])
    payload_b = _flash_payload("order-b", items=[("PHONE-001", 1, "20.00")])
    payload_c = _flash_payload("order-c", items=[("PHONE-001", 1, "20.00")])
    monkeypatch.setattr(
        process_order,
        "_client",
        lambda: _SelectiveFailureClient("order-b"),
    )

    result = process_order.lambda_handler(
        _sqs_event(("msg-a", payload_a), ("msg-b", payload_b), ("msg-c", payload_c)),
        None,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-b"}]}
    assert _get_order(orders, "order-a")["status"] == "confirmed"
    assert _get_order(orders, "order-b")["status"] == "queued"
    assert _get_order(orders, "order-c")["status"] == "confirmed"
    phone = _get_inventory(inventory, "PHONE-001")
    assert phone["available"] == Decimal("8")
    assert phone["reserved"] == Decimal("2")


class _FailingOrdersUpdateTable:
    def __init__(self, real_table):
        self._real = real_table

    def get_item(self, **kwargs):
        return self._real.get_item(**kwargs)

    def update_item(self, **kwargs):
        raise ClientError(
            {
                "Error": {
                    "Code": "ProvisionedThroughputExceededException",
                    "Message": "throttled",
                }
            },
            "UpdateItem",
        )


def test_rejection_status_write_failure_is_retryable(aws_pipeline, monkeypatch):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(inventory, "PHONE-001", available=0, reserved=0, updated_at=111)
    orders.put_item(Item=_order_item("order-1", items=[("PHONE-001", 1, "20.00")]))
    payload = _flash_payload("order-1", items=[("PHONE-001", 1, "20.00")])
    monkeypatch.setattr(
        process_order,
        "_table",
        lambda: _FailingOrdersUpdateTable(orders),
    )

    first = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert first == {"batchItemFailures": [{"itemIdentifier": "msg-1"}]}
    order = _get_order(orders, "order-1")
    assert order["status"] == "queued"
    assert "failure_reason" not in order
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 0, "reserved": 0, "updated_at": 111},
    )

    monkeypatch.setattr(process_order, "_table", lambda: orders)
    second = process_order.lambda_handler(_sqs_event(("msg-1", payload)), None)

    assert second == {"batchItemFailures": []}
    order = _get_order(orders, "order-1")
    assert order["status"] == "rejected_out_of_stock"
    assert order["failure_reason"] == "out_of_stock"
    _assert_inventory_unchanged(
        inventory,
        "PHONE-001",
        {"available": 0, "reserved": 0, "updated_at": 111},
    )


# ---------------------------------------------------------------------------
# F. End-to-end with real intake/outbox payload and notifications
# ---------------------------------------------------------------------------


def test_place_order_to_outbox_publisher_process_order_and_notify(aws_pipeline):
    orders = aws_pipeline["table"]
    inventory = aws_pipeline["inventory_table"]
    _put_inventory(
        inventory,
        "PHONE-001",
        available=5,
        reserved=0,
        unit_price="20.00",
        updated_at=111,
    )
    place_event = {
        "rawPath": f"/sales/{SALE_ID}/orders",
        "requestContext": {
            "http": {"method": "POST"},
            "authorizer": {"jwt": {"claims": {"sub": "C001"}}},
        },
        "pathParameters": {"sale_id": SALE_ID},
        "headers": {
            "Idempotency-Key": "idem-e2e",
            "X-Correlation-Id": "corr-e2e",
        },
        "body": json.dumps(
            {
                "items": [{"sku": "PHONE-001", "quantity": 2}],
            }
        ),
    }
    response = place_order.lambda_handler(place_event, None)
    assert response["statusCode"] == 202, response
    order_id = json.loads(response["body"])["order_id"]

    outbox_item = aws_pipeline["outbox_table"].scan()["Items"][0]
    serializer = TypeSerializer()
    outbox_record = {
        "eventID": "event-outbox",
        "eventName": "INSERT",
        "dynamodb": {
            "SequenceNumber": "seq-outbox",
            "NewImage": {
                key: serializer.serialize(value) for key, value in outbox_item.items()
            },
        },
    }
    published = outbox_publisher.lambda_handler({"Records": [outbox_record]}, None)
    assert published == {"batchItemFailures": []}

    messages = _receive_messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert len(messages) == 1
    queued_order = _get_order(orders, order_id)
    assert queued_order["status"] == "queued"

    processed = process_order.lambda_handler(
        _sqs_event((messages[0]["MessageId"], messages[0]["Body"])),
        None,
    )
    assert processed == {"batchItemFailures": []}

    confirmed_order = _get_order(orders, order_id)
    assert confirmed_order["status"] == "confirmed"
    assert confirmed_order["correlation_id"] == "corr-e2e"
    phone = _get_inventory(inventory, "PHONE-001")
    assert phone["available"] == Decimal("3")
    assert phone["reserved"] == Decimal("2")

    modify_record = {
        "eventName": "MODIFY",
        "dynamodb": {
            "OldImage": {
                key: serializer.serialize(value) for key, value in queued_order.items()
            },
            "NewImage": {
                key: serializer.serialize(value) for key, value in confirmed_order.items()
            },
        },
    }
    notification = notify.lambda_handler({"Records": [modify_record]}, None)
    assert notification == {"batchItemFailures": []}

    notifications = _receive_messages(
        aws_pipeline["sqs"],
        aws_pipeline["verification_queue_url"],
    )
    assert len(notifications) == 1
    envelope = json.loads(notifications[0]["Body"])
    message = json.loads(envelope["Message"])
    assert message["order_id"] == order_id
    assert message["customer_id"] == "C001"
    assert message["total"] == 40.0
    assert message["status"] == "confirmed"
    assert envelope["MessageAttributes"]["correlation_id"]["Value"] == "corr-e2e"


# ---------------------------------------------------------------------------
# G. Legacy regression
# ---------------------------------------------------------------------------


def test_legacy_message_without_flash_fields_still_uses_legacy_confirmed_path(
    aws_pipeline,
):
    orders = aws_pipeline["table"]
    legacy_body = {
        "order_id": "legacy-order-1",
        "customer_id": "cust-legacy",
        "items": [{"sku": "SKU-1", "quantity": 2, "unit_price": 10.0}],
        "total": 20.0,
        "correlation_id": "corr-legacy",
    }

    result = process_order.lambda_handler(
        _sqs_event(("msg-legacy", legacy_body)),
        None,
    )

    assert result == {"batchItemFailures": []}
    order = _get_order(orders, "legacy-order-1")
    assert order["status"] == "confirmed"
    assert order["customer_id"] == "cust-legacy"
    assert order["total"] == Decimal("20.0")
    assert order["items"][0]["unit_price"] == Decimal("10.0")
    assert order["created_at"]
    assert "updated_at" not in order
    assert "sale_id" not in order
