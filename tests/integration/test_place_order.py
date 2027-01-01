from __future__ import annotations

import inspect
import json
import time
from decimal import Decimal

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from handlers import (
    inventory_admin,
    notify,
    outbox_publisher,
    place_order,
    process_order,
    validate_order,
)

SALE_ID = "sale-1"
DEFAULT_SUBJECT = "C001"
DEFAULT_ORDER = {
    "items": [{"sku": "PHONE-001", "quantity": 2}],
}
DEFAULT_INVENTORY = [
    {"sku": "PHONE-001", "stock": 10, "unit_price": "20000.00"},
    {"sku": "CASE-001", "stock": 5, "unit_price": "1500.50"},
]


def _seed_inventory(aws_pipeline, sale_id: str = SALE_ID, items=None):
    response = inventory_admin.lambda_handler(
        {
            "operation": "create_inventory",
            "sale_id": sale_id,
            "items": items if items is not None else DEFAULT_INVENTORY,
        },
        None,
    )
    assert response["statusCode"] == 201, response


def _authorizer(subject: str = DEFAULT_SUBJECT) -> dict:
    return {"jwt": {"claims": {"sub": subject}}}


def _derived_key(
    client_key: str = "idem-1",
    *,
    sale_id: str = SALE_ID,
    subject: str = DEFAULT_SUBJECT,
) -> str:
    return place_order.derive_idempotency_key(sale_id, subject, client_key)


def _event(
    *,
    sale_id: str = SALE_ID,
    payload=None,
    idempotency_key="idem-1",
    headers=None,
    method: str = "POST",
    raw_path_only: bool = False,
    raw_body=None,
    include_path_parameters: bool = True,
    subject: str | None = DEFAULT_SUBJECT,
):
    body = (
        raw_body
        if raw_body is not None
        else json.dumps(DEFAULT_ORDER if payload is None else payload)
    )
    event_headers = dict(headers) if headers is not None else {}
    if headers is None and idempotency_key is not None:
        event_headers["Idempotency-Key"] = idempotency_key
    request_context: dict = {"http": {"method": method}}
    if subject is not None:
        request_context["authorizer"] = _authorizer(subject)
    event = {
        "rawPath": f"/sales/{sale_id}/orders",
        "requestContext": request_context,
        "headers": event_headers,
        "body": body,
    }
    if not raw_path_only:
        event["pathParameters"] = {"sale_id": sale_id} if include_path_parameters else {}
    return event


def _body(response):
    return json.loads(response["body"])


def _scan(table):
    return table.scan()["Items"]


def _assert_no_records(aws_pipeline):
    assert _scan(aws_pipeline["table"]) == []
    assert _scan(aws_pipeline["idempotency_table"]) == []
    assert _scan(aws_pipeline["outbox_table"]) == []


def _receive_messages(aws_pipeline):
    response = aws_pipeline["sqs"].receive_message(
        QueueUrl=aws_pipeline["main_queue_url"],
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    )
    return response.get("Messages", [])


def _sqs_event(message: dict) -> dict:
    return {
        "Records": [
            {
                "messageId": message["MessageId"],
                "body": message["Body"],
                "receiptHandle": message.get("ReceiptHandle", "receipt-1"),
            }
        ]
    }


def _inventory_item(aws_pipeline, sale_id: str = SALE_ID, sku: str = "PHONE-001"):
    return aws_pipeline["inventory_table"].get_item(
        Key={"sale_id": sale_id, "sku": sku},
        ConsistentRead=True,
    ).get("Item")


def _dynamodb_record(
    item: dict,
    *,
    event_name: str = "INSERT",
    old_item: dict | None = None,
    event_id: str = "event-1",
) -> dict:
    serializer = TypeSerializer()
    record = {
        "eventID": event_id,
        "eventName": event_name,
        "dynamodb": {
            "NewImage": {
                key: serializer.serialize(value) for key, value in item.items()
            }
        },
    }
    if old_item is not None:
        record["dynamodb"]["OldImage"] = {
            key: serializer.serialize(value) for key, value in old_item.items()
        }
    return record


def _install_lost_response_client(
    monkeypatch,
    *,
    error_factory,
    commit: bool = True,
):
    """Make the next transaction commit (optionally) and then lose the reply."""
    real_client = place_order._client()
    calls = {"transact_write_items": 0}

    class LostResponseClient:
        def transact_write_items(self, **kwargs):
            calls["transact_write_items"] += 1
            if commit:
                real_client.transact_write_items(**kwargs)
            raise error_factory()

    monkeypatch.setattr(place_order, "_client", lambda: LostResponseClient())
    return calls


def test_place_order_success_creates_order_idempotency_and_outbox(aws_pipeline):
    _seed_inventory(aws_pipeline)
    before = int(time.time())
    event = _event(
        headers={"Idempotency-Key": "idem-1", "X-Correlation-Id": "corr-123"},
    )

    response = place_order.lambda_handler(event, None)
    after = int(time.time())

    assert response["statusCode"] == 202
    assert response["headers"]["Content-Type"] == "application/json"
    body = _body(response)
    assert set(body) == {"order_id", "status", "correlation_id", "duplicate"}
    assert body["status"] == "queued"
    assert body["correlation_id"] == "corr-123"
    assert body["duplicate"] is False
    assert body["order_id"]

    orders = _scan(aws_pipeline["table"])
    assert len(orders) == 1
    order = orders[0]
    assert order["order_id"] == body["order_id"]
    assert order["sale_id"] == SALE_ID
    assert order["customer_id"] == DEFAULT_SUBJECT
    assert order["owner_subject"] == DEFAULT_SUBJECT
    assert order["status"] == "queued"
    assert order["correlation_id"] == "corr-123"
    derived_key = _derived_key("idem-1")
    assert order["idempotency_key"] == derived_key
    assert order["request_hash"]
    assert len(order["request_hash"]) == 64
    assert order["created_at"] == order["updated_at"]
    assert before <= int(order["created_at"]) <= after
    assert order["total"] == Decimal("40000.00")
    assert order["items"] == [
        {
            "sku": "PHONE-001",
            "quantity": Decimal("2"),
            "unit_price": Decimal("20000.00"),
            "line_total": Decimal("40000.00"),
        }
    ]

    idempotency_records = _scan(aws_pipeline["idempotency_table"])
    assert len(idempotency_records) == 1
    idem = idempotency_records[0]
    assert idem["sale_id"] == SALE_ID
    assert idem["idempotency_key"] == derived_key
    assert idem["client_idempotency_key"] == "idem-1"
    assert idem["owner_subject"] == DEFAULT_SUBJECT
    assert idem["order_id"] == body["order_id"]
    assert idem["request_hash"] == order["request_hash"]
    assert idem["created_at"] == order["created_at"]
    assert int(idem["expires_at"]) == int(idem["created_at"]) + place_order.IDEMPOTENCY_TTL_SECONDS

    outbox_records = _scan(aws_pipeline["outbox_table"])
    assert len(outbox_records) == 1
    outbox = outbox_records[0]
    assert outbox["outbox_id"]
    assert outbox["order_id"] == body["order_id"]
    assert outbox["sale_id"] == SALE_ID
    assert outbox["event_type"] == "ORDER_QUEUED"
    assert outbox["status"] == "PENDING"
    assert int(outbox["created_at"]) == int(order["created_at"])
    assert isinstance(outbox["payload"], str)

    payload = json.loads(outbox["payload"])
    assert payload["order_id"] == body["order_id"]
    assert payload["sale_id"] == SALE_ID
    assert payload["customer_id"] == DEFAULT_SUBJECT
    assert payload["correlation_id"] == "corr-123"
    assert payload["request_hash"] == order["request_hash"]
    assert payload["idempotency_key"] == derived_key
    assert payload["items"] == [
        {
            "sku": "PHONE-001",
            "quantity": 2,
            "unit_price": "20000.00",
            "line_total": "40000.00",
        }
    ]
    assert payload["total"] == "40000.00"

    assert _receive_messages(aws_pipeline) == []


def test_place_order_uses_server_side_decimal_pricing_without_precision_loss(aws_pipeline):
    _seed_inventory(
        aws_pipeline,
        items=[
            {"sku": "COIN-001", "stock": 100, "unit_price": "0.10"},
            {"sku": "CABLE-001", "stock": 100, "unit_price": "19.99"},
        ],
    )
    payload = {
        "items": [
            {"sku": "COIN-001", "quantity": 3},
            {"sku": "CABLE-001", "quantity": 3},
        ],
    }

    response = place_order.lambda_handler(_event(payload=payload), None)

    assert response["statusCode"] == 202
    order = _scan(aws_pipeline["table"])[0]
    assert order["items"] == [
        {
            "sku": "COIN-001",
            "quantity": Decimal("3"),
            "unit_price": Decimal("0.10"),
            "line_total": Decimal("0.30"),
        },
        {
            "sku": "CABLE-001",
            "quantity": Decimal("3"),
            "unit_price": Decimal("19.99"),
            "line_total": Decimal("59.97"),
        },
    ]
    assert order["total"] == Decimal("60.27")

    outbox_payload = json.loads(_scan(aws_pipeline["outbox_table"])[0]["payload"])
    assert [item["line_total"] for item in outbox_payload["items"]] == ["0.30", "59.97"]
    assert [item["unit_price"] for item in outbox_payload["items"]] == ["0.10", "19.99"]
    assert outbox_payload["total"] == "60.27"


def test_place_order_accepts_reordered_json_for_better_hash_determinism(aws_pipeline):
    _seed_inventory(aws_pipeline)
    first = place_order.lambda_handler(_event(idempotency_key="idem-1"), None)
    assert first["statusCode"] == 202
    first_body = _body(first)

    reordered_body = '{"items":[{"quantity":2,"sku":"PHONE-001"}]}'
    second = place_order.lambda_handler(
        _event(idempotency_key="idem-1", raw_body=reordered_body), None
    )

    assert second["statusCode"] == 200
    second_body = _body(second)
    assert second_body["duplicate"] is True
    assert second_body["order_id"] == first_body["order_id"]
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1


@pytest.mark.parametrize(
    "stored_status", ["queued", "confirmed", "rejected_out_of_stock"]
)
def test_place_order_duplicate_returns_actual_stored_order_status(
    aws_pipeline, stored_status
):
    _seed_inventory(aws_pipeline)
    key = f"status-{stored_status}"
    first = place_order.lambda_handler(_event(idempotency_key=key), None)
    assert first["statusCode"] == 202
    order_id = _body(first)["order_id"]

    aws_pipeline["table"].update_item(
        Key={"order_id": order_id},
        UpdateExpression="SET #status = :status",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": stored_status},
    )
    idempotency_before = _scan(aws_pipeline["idempotency_table"])
    outbox_before = _scan(aws_pipeline["outbox_table"])

    replay = place_order.lambda_handler(
        _event(
            headers={
                "Idempotency-Key": key,
                "X-Correlation-Id": "corr-replay",
            }
        ),
        None,
    )

    assert replay["statusCode"] == 200
    assert _body(replay) == {
        "order_id": order_id,
        "status": stored_status,
        "correlation_id": "corr-replay",
        "duplicate": True,
    }
    orders = _scan(aws_pipeline["table"])
    assert len(orders) == 1
    assert orders[0]["order_id"] == order_id
    assert orders[0]["status"] == stored_status
    assert _scan(aws_pipeline["idempotency_table"]) == idempotency_before
    assert _scan(aws_pipeline["outbox_table"]) == outbox_before


def test_place_order_duplicate_returns_500_when_referenced_order_is_missing(
    aws_pipeline,
):
    _seed_inventory(aws_pipeline)
    key = "missing-order"
    first = place_order.lambda_handler(_event(idempotency_key=key), None)
    assert first["statusCode"] == 202
    order_id = _body(first)["order_id"]

    aws_pipeline["table"].delete_item(Key={"order_id": order_id})
    idempotency_before = _scan(aws_pipeline["idempotency_table"])
    outbox_before = _scan(aws_pipeline["outbox_table"])

    replay = place_order.lambda_handler(_event(idempotency_key=key), None)

    assert replay["statusCode"] == 500
    assert _body(replay) == {"error": "order_consistency_error"}
    assert _scan(aws_pipeline["table"]) == []
    assert _scan(aws_pipeline["idempotency_table"]) == idempotency_before
    assert _scan(aws_pipeline["outbox_table"]) == outbox_before


def test_place_order_duplicate_returns_500_when_order_status_is_missing(aws_pipeline):
    _seed_inventory(aws_pipeline)
    key = "missing-status"
    first = place_order.lambda_handler(_event(idempotency_key=key), None)
    assert first["statusCode"] == 202
    order_id = _body(first)["order_id"]

    aws_pipeline["table"].update_item(
        Key={"order_id": order_id},
        UpdateExpression="REMOVE #status",
        ExpressionAttributeNames={"#status": "status"},
    )
    idempotency_before = _scan(aws_pipeline["idempotency_table"])
    outbox_before = _scan(aws_pipeline["outbox_table"])

    replay = place_order.lambda_handler(_event(idempotency_key=key), None)

    assert replay["statusCode"] == 500
    assert _body(replay) == {"error": "order_consistency_error"}
    assert len(_scan(aws_pipeline["table"])) == 1
    assert _scan(aws_pipeline["idempotency_table"]) == idempotency_before
    assert _scan(aws_pipeline["outbox_table"]) == outbox_before


def test_place_order_accepts_idempotency_key_at_dynamodb_sort_key_limit(aws_pipeline):
    _seed_inventory(aws_pipeline)
    key = "k" * place_order.MAX_IDEMPOTENCY_KEY_BYTES

    first = place_order.lambda_handler(_event(idempotency_key=key), None)
    replay = place_order.lambda_handler(_event(idempotency_key=key), None)

    assert first["statusCode"] == 202
    assert replay["statusCode"] == 200
    assert _body(replay)["duplicate"] is True
    assert _body(replay)["order_id"] == _body(first)["order_id"]
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1


def test_place_order_rejects_idempotency_key_over_dynamodb_sort_key_limit(aws_pipeline):
    _seed_inventory(aws_pipeline)
    key = "k" * (place_order.MAX_IDEMPOTENCY_KEY_BYTES + 1)

    response = place_order.lambda_handler(_event(idempotency_key=key), None)

    assert response["statusCode"] == 400
    assert any("at most 1024" in error for error in _body(response)["errors"])
    _assert_no_records(aws_pipeline)


def test_place_order_different_idempotency_keys_create_separate_orders(aws_pipeline):
    _seed_inventory(aws_pipeline)

    first = place_order.lambda_handler(_event(idempotency_key="key-1"), None)
    second = place_order.lambda_handler(_event(idempotency_key="key-2"), None)

    assert first["statusCode"] == 202
    assert second["statusCode"] == 202
    assert _body(first)["order_id"] != _body(second)["order_id"]
    assert len(_scan(aws_pipeline["table"])) == 2
    assert len(_scan(aws_pipeline["idempotency_table"])) == 2
    assert len(_scan(aws_pipeline["outbox_table"])) == 2


def test_place_order_same_key_different_payload_returns_409(aws_pipeline):
    _seed_inventory(aws_pipeline)
    first = place_order.lambda_handler(_event(idempotency_key="idem-1"), None)
    assert first["statusCode"] == 202
    first_body = _body(first)

    conflicting = {
        "items": [{"sku": "PHONE-001", "quantity": 3}],
    }
    response = place_order.lambda_handler(
        _event(payload=conflicting, idempotency_key="idem-1"), None
    )

    assert response["statusCode"] == 409
    assert _body(response) == {"error": "idempotency_conflict"}
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1
    stored_order = _scan(aws_pipeline["table"])[0]
    assert stored_order["order_id"] == first_body["order_id"]
    assert stored_order["total"] == Decimal("40000.00")


def test_place_order_concurrent_duplicate_race_returns_existing_order(aws_pipeline, monkeypatch):
    _seed_inventory(aws_pipeline)
    first = place_order.lambda_handler(_event(idempotency_key="race-1"), None)
    assert first["statusCode"] == 202
    first_body = _body(first)

    real_get_record = place_order._get_idempotency_record
    calls = {"count": 0}

    def stale_first_read(sale_id, idempotency_key):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_get_record(sale_id, idempotency_key)

    monkeypatch.setattr(place_order, "_get_idempotency_record", stale_first_read)

    second = place_order.lambda_handler(_event(idempotency_key="race-1"), None)

    assert second["statusCode"] == 200
    second_body = _body(second)
    assert second_body["duplicate"] is True
    assert second_body["order_id"] == first_body["order_id"]
    assert second_body["status"] == "queued"
    assert calls["count"] == 2
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1


def test_place_order_concurrent_conflicting_race_returns_409(aws_pipeline, monkeypatch):
    _seed_inventory(aws_pipeline)
    first = place_order.lambda_handler(_event(idempotency_key="race-2"), None)
    assert first["statusCode"] == 202

    real_get_record = place_order._get_idempotency_record
    calls = {"count": 0}

    def stale_first_read(sale_id, idempotency_key):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_get_record(sale_id, idempotency_key)

    monkeypatch.setattr(place_order, "_get_idempotency_record", stale_first_read)

    conflicting = {
        "items": [{"sku": "PHONE-001", "quantity": 4}],
    }
    second = place_order.lambda_handler(
        _event(payload=conflicting, idempotency_key="race-2"), None
    )

    assert second["statusCode"] == 409
    assert _body(second) == {"error": "idempotency_conflict"}
    assert calls["count"] == 2
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1


def test_place_order_rolls_back_when_inventory_price_changes_during_intake(
    aws_pipeline, monkeypatch
):
    _seed_inventory(aws_pipeline)
    real_get_unit_prices = place_order.get_unit_prices

    def racing_get_unit_prices(sale_id, skus):
        prices = real_get_unit_prices(sale_id, skus)
        aws_pipeline["inventory_table"].update_item(
            Key={"sale_id": sale_id, "sku": "PHONE-001"},
            UpdateExpression="SET unit_price = :new_price",
            ExpressionAttributeValues={":new_price": Decimal("21000.00")},
        )
        return prices

    with monkeypatch.context() as patcher:
        patcher.setattr(place_order, "get_unit_prices", racing_get_unit_prices)
        response = place_order.lambda_handler(_event(idempotency_key="price-race"), None)

    assert response["statusCode"] == 409
    assert _body(response) == {
        "error": "inventory_price_changed",
        "sale_id": SALE_ID,
        "skus": ["PHONE-001"],
    }
    _assert_no_records(aws_pipeline)
    stored = aws_pipeline["inventory_table"].get_item(
        Key={"sale_id": SALE_ID, "sku": "PHONE-001"}
    )["Item"]
    assert stored["unit_price"] == Decimal("21000.00")

    retry = place_order.lambda_handler(_event(idempotency_key="price-race"), None)
    assert retry["statusCode"] == 202
    order = _scan(aws_pipeline["table"])[0]
    assert order["total"] == Decimal("42000.00")
    outbox_payload = json.loads(_scan(aws_pipeline["outbox_table"])[0]["payload"])
    assert outbox_payload["total"] == "42000.00"
    assert outbox_payload["items"][0]["unit_price"] == "21000.00"


def test_place_order_rolls_back_when_inventory_sku_disappears_during_intake(
    aws_pipeline, monkeypatch
):
    _seed_inventory(aws_pipeline)
    real_get_unit_prices = place_order.get_unit_prices

    def racing_get_unit_prices(sale_id, skus):
        prices = real_get_unit_prices(sale_id, skus)
        aws_pipeline["inventory_table"].delete_item(
            Key={"sale_id": sale_id, "sku": "PHONE-001"}
        )
        return prices

    with monkeypatch.context() as patcher:
        patcher.setattr(place_order, "get_unit_prices", racing_get_unit_prices)
        response = place_order.lambda_handler(
            _event(idempotency_key="sku-disappeared"), None
        )

    assert response["statusCode"] == 409
    assert _body(response)["error"] == "inventory_price_changed"
    assert _body(response)["skus"] == ["PHONE-001"]
    _assert_no_records(aws_pipeline)


def test_place_order_bounded_retry_then_409_for_unresolved_transaction_conflict(
    aws_pipeline, monkeypatch
):
    _seed_inventory(aws_pipeline)
    calls = {"count": 0}

    class AlwaysCancelledClient:
        def transact_write_items(self, **kwargs):
            calls["count"] += 1
            raise ClientError(
                {
                    "Error": {
                        "Code": "TransactionCanceledException",
                        "Message": "Transaction cancelled",
                    },
                    "CancellationReasons": [
                        {"Code": "TransactionConflict"},
                        {"Code": "None"},
                        {"Code": "None"},
                        {"Code": "None"},
                    ],
                },
                "TransactWriteItems",
            )

    monkeypatch.setattr(place_order, "_client", lambda: AlwaysCancelledClient())

    response = place_order.lambda_handler(_event(idempotency_key="conflict-key"), None)

    assert response["statusCode"] == 409
    assert _body(response) == {"error": "transaction_conflict"}
    assert calls["count"] == place_order.MAX_TRANSACTION_ATTEMPTS
    _assert_no_records(aws_pipeline)


@pytest.mark.parametrize(
    ("payload", "expected_field"),
    [
        ({**DEFAULT_ORDER, "unit_price": "1.00"}, "unit_price"),
        ({**DEFAULT_ORDER, "total": "1.00"}, "total"),
        ({**DEFAULT_ORDER, "order_id": "client-order-id"}, "order_id"),
        (
            {
                "items": [
                    {"sku": "PHONE-001", "quantity": 2, "unit_price": "1.00"}
                ],
            },
            "unit_price",
        ),
        (
            {
                "items": [{"sku": "PHONE-001", "quantity": 2, "total": "1.00"}],
            },
            "total",
        ),
        (
            {
                "items": [
                    {"sku": "PHONE-001", "quantity": 2, "order_id": "client-order-id"}
                ],
            },
            "order_id",
        ),
    ],
)
def test_place_order_rejects_client_supplied_price_total_or_order_id(
    aws_pipeline, payload, expected_field
):
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(_event(payload=payload), None)

    assert response["statusCode"] == 400
    errors = _body(response)["errors"]
    assert any(
        expected_field in error and "must not be supplied" in error for error in errors
    )
    _assert_no_records(aws_pipeline)
    assert _receive_messages(aws_pipeline) == []


@pytest.mark.parametrize(
    "payload",
    [
        {**DEFAULT_ORDER, "notes": "leave at door"},
        {
            "items": [{"sku": "PHONE-001", "quantity": 2, "notes": "leave at door"}],
        },
    ],
)
def test_place_order_rejects_unsupported_fields(aws_pipeline, payload):
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(_event(payload=payload), None)

    assert response["statusCode"] == 400
    assert any(
        "not a supported field" in error for error in _body(response)["errors"]
    )
    _assert_no_records(aws_pipeline)


@pytest.mark.parametrize("quantity", [0, -1, 1.5, True, "2", None])
def test_place_order_rejects_invalid_quantities(aws_pipeline, quantity):
    _seed_inventory(aws_pipeline)
    payload = {
        "items": [{"sku": "PHONE-001", "quantity": quantity}],
    }

    response = place_order.lambda_handler(_event(payload=payload), None)

    assert response["statusCode"] == 400
    assert any("quantity" in error for error in _body(response)["errors"])
    _assert_no_records(aws_pipeline)


@pytest.mark.parametrize(
    "item",
    [
        {"quantity": 1},
        {"sku": None, "quantity": 1},
        {"sku": "", "quantity": 1},
        {"sku": "   ", "quantity": 1},
        {"sku": 123, "quantity": 1},
    ],
)
def test_place_order_rejects_missing_or_invalid_sku(aws_pipeline, item):
    _seed_inventory(aws_pipeline)
    payload = {"items": [item]}

    response = place_order.lambda_handler(_event(payload=payload), None)

    assert response["statusCode"] == 400
    assert any("sku" in error for error in _body(response)["errors"])
    _assert_no_records(aws_pipeline)


def test_place_order_unknown_sku_returns_404_and_writes_nothing(aws_pipeline):
    _seed_inventory(aws_pipeline)
    payload = {
        "items": [{"sku": "UNKNOWN-001", "quantity": 1}],
    }

    response = place_order.lambda_handler(_event(payload=payload), None)

    assert response["statusCode"] == 404
    assert _body(response) == {
        "error": "inventory_not_found",
        "sale_id": SALE_ID,
        "missing_skus": ["UNKNOWN-001"],
    }
    _assert_no_records(aws_pipeline)
    assert _receive_messages(aws_pipeline) == []


def test_place_order_unknown_sale_returns_404_and_writes_nothing(aws_pipeline):
    response = place_order.lambda_handler(_event(), None)

    assert response["statusCode"] == 404
    assert _body(response) == {
        "error": "inventory_not_found",
        "sale_id": SALE_ID,
        "missing_skus": ["PHONE-001"],
    }
    _assert_no_records(aws_pipeline)


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Idempotency-Key": ""},
        {"Idempotency-Key": "   "},
    ],
)
def test_place_order_requires_idempotency_key_header(aws_pipeline, headers):
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(_event(headers=headers), None)

    assert response["statusCode"] == 400
    assert any(
        "Idempotency-Key" in error for error in _body(response)["errors"]
    )
    _assert_no_records(aws_pipeline)


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
def test_place_order_rejects_non_post_http_methods(aws_pipeline, method):
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(_event(method=method), None)

    assert response["statusCode"] == 405
    assert _body(response) == {"error": "method_not_allowed"}
    _assert_no_records(aws_pipeline)


def test_place_order_malformed_and_missing_request_fields_return_400(aws_pipeline):
    _seed_inventory(aws_pipeline)

    malformed = place_order.lambda_handler(
        _event(raw_body="not valid json"), None
    )
    assert malformed["statusCode"] == 400
    assert any("not valid JSON" in error for error in _body(malformed)["errors"])

    non_object = place_order.lambda_handler(_event(raw_body="[]"), None)
    assert non_object["statusCode"] == 400
    assert any("JSON object" in error for error in _body(non_object)["errors"])

    missing_body_event = _event()
    missing_body_event["body"] = None
    missing_body = place_order.lambda_handler(missing_body_event, None)
    assert missing_body["statusCode"] == 400
    assert any("required" in error for error in _body(missing_body)["errors"])

    missing_sale_event = {
        "requestContext": {
            "http": {"method": "POST"},
            "authorizer": _authorizer(),
        },
        "headers": {"Idempotency-Key": "idem-1"},
        "body": json.dumps(DEFAULT_ORDER),
    }
    missing_sale = place_order.lambda_handler(missing_sale_event, None)
    assert missing_sale["statusCode"] == 400
    assert any("sale_id" in error for error in _body(missing_sale)["errors"])

    body_customer = place_order.lambda_handler(
        _event(
            payload={
                "customer_id": "other-customer",
                "items": [{"sku": "PHONE-001", "quantity": 1}],
            }
        ),
        None,
    )
    assert body_customer["statusCode"] == 400
    assert any("customer_id" in error for error in _body(body_customer)["errors"])
    _assert_no_records(aws_pipeline)


def test_place_order_accepts_raw_path_and_lowercase_headers(aws_pipeline):
    _seed_inventory(aws_pipeline)
    event = {
        "rawPath": f"/sales/{SALE_ID}/orders",
        "requestContext": {
            "http": {"method": "POST"},
            "authorizer": _authorizer(),
        },
        "headers": {"idempotency-key": "lowercase-key"},
        "body": json.dumps(DEFAULT_ORDER),
    }

    response = place_order.lambda_handler(event, None)

    assert response["statusCode"] == 202
    body = _body(response)
    assert body["duplicate"] is False
    assert body["correlation_id"]
    order = _scan(aws_pipeline["table"])[0]
    assert order["idempotency_key"] == _derived_key("lowercase-key")
    assert order["correlation_id"] == body["correlation_id"]


def test_legacy_post_orders_remains_unchanged(aws_pipeline):
    legacy_payload = {
        "customer_id": "cust-1",
        "items": [{"sku": "SKU-1", "quantity": 2, "unit_price": 10.0}],
        "total": 20.0,
    }

    response = validate_order.lambda_handler(
        {"headers": {}, "body": json.dumps(legacy_payload)}, None
    )

    assert response["statusCode"] == 202
    assert _body(response)["status"] == "accepted"
    messages = _receive_messages(aws_pipeline)
    assert len(messages) == 1
    message_body = json.loads(messages[0]["Body"])
    assert message_body["customer_id"] == "cust-1"
    assert message_body["total"] == 20.0
    _assert_no_records(aws_pipeline)


def test_place_order_never_calls_sqs(aws_pipeline):
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(_event(), None)

    assert response["statusCode"] == 202
    assert _receive_messages(aws_pipeline) == []
    source = inspect.getsource(place_order)
    assert "order_queue_url" not in source
    assert "send_message" not in source
    assert 'client("sqs"' not in source


def test_place_order_lost_response_after_commit_returns_503_and_same_key_replay_recovers(
    aws_pipeline, monkeypatch
):
    _seed_inventory(aws_pipeline)
    calls = _install_lost_response_client(
        monkeypatch,
        error_factory=lambda: ReadTimeoutError(
            endpoint_url="https://dynamodb.us-east-1.amazonaws.com"
        ),
    )
    key = "lost-response-1"
    attempts = []

    failed = place_order.lambda_handler(
        _event(
            payload=DEFAULT_ORDER,
            idempotency_key=key,
            headers={
                "Idempotency-Key": key,
                "X-Correlation-Id": "corr-initial",
            },
        ),
        None,
    )
    failed_body = _body(failed)
    attempts.append({"phase": "initial", "status": failed["statusCode"], "body": failed_body})

    assert failed["statusCode"] == 503
    assert failed_body == {"error": "service_unavailable"}
    assert calls["transact_write_items"] == 1
    assert _receive_messages(aws_pipeline) == []
    inventory_before = _inventory_item(aws_pipeline)
    assert inventory_before["available"] == Decimal("10")
    assert inventory_before["reserved"] == Decimal("0")

    orders = _scan(aws_pipeline["table"])
    assert len(orders) == 1
    order = orders[0]
    order_id = order["order_id"]
    assert order["status"] == "queued"
    assert order["idempotency_key"] == _derived_key(key)
    idempotency_records = _scan(aws_pipeline["idempotency_table"])
    assert len(idempotency_records) == 1
    assert idempotency_records[0]["order_id"] == order_id
    outbox_records = _scan(aws_pipeline["outbox_table"])
    assert len(outbox_records) == 1
    assert outbox_records[0]["order_id"] == order_id
    assert outbox_records[0]["event_type"] == "ORDER_QUEUED"
    assert outbox_records[0]["status"] == "PENDING"

    recovery = place_order.lambda_handler(
        _event(
            payload=DEFAULT_ORDER,
            idempotency_key=key,
            headers={
                "Idempotency-Key": key,
                "X-Correlation-Id": "corr-recovery",
            },
        ),
        None,
    )
    recovery_body = _body(recovery)
    attempts.append(
        {"phase": "recovery", "status": recovery["statusCode"], "body": recovery_body}
    )

    assert recovery["statusCode"] == 200
    assert recovery_body == {
        "order_id": order_id,
        "status": "queued",
        "correlation_id": "corr-recovery",
        "duplicate": True,
    }
    assert attempts == [
        {
            "phase": "initial",
            "status": 503,
            "body": {"error": "service_unavailable"},
        },
        {
            "phase": "recovery",
            "status": 200,
            "body": recovery_body,
        },
    ]
    assert calls["transact_write_items"] == 1
    assert _scan(aws_pipeline["table"]) == orders
    assert _scan(aws_pipeline["idempotency_table"]) == idempotency_records
    assert _scan(aws_pipeline["outbox_table"]) == outbox_records
    assert _receive_messages(aws_pipeline) == []
    assert _inventory_item(aws_pipeline) == inventory_before

    conflicting_payload = {
        "items": [{"sku": "PHONE-001", "quantity": 3}],
    }
    conflict = place_order.lambda_handler(
        _event(payload=conflicting_payload, idempotency_key=key),
        None,
    )
    assert conflict["statusCode"] == 409
    assert _body(conflict) == {"error": "idempotency_conflict"}
    assert calls["transact_write_items"] == 1
    assert _scan(aws_pipeline["table"]) == orders
    assert _scan(aws_pipeline["idempotency_table"]) == idempotency_records
    assert _scan(aws_pipeline["outbox_table"]) == outbox_records
    assert _receive_messages(aws_pipeline) == []


def test_lost_response_recovery_full_pipeline_creates_one_reservation_and_notification(
    aws_pipeline, monkeypatch
):
    _seed_inventory(aws_pipeline)
    calls = _install_lost_response_client(
        monkeypatch,
        error_factory=lambda: ReadTimeoutError(
            endpoint_url="https://dynamodb.us-east-1.amazonaws.com"
        ),
    )
    key = "lost-response-e2e"
    payload = DEFAULT_ORDER
    attempts = []

    failed = place_order.lambda_handler(
        _event(
            payload=payload,
            idempotency_key=key,
            headers={"Idempotency-Key": key, "X-Correlation-Id": "corr-e2e"},
        ),
        None,
    )
    attempts.append(("initial", failed["statusCode"], _body(failed)))
    assert failed["statusCode"] == 503
    assert _body(failed) == {"error": "service_unavailable"}
    assert calls["transact_write_items"] == 1
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1
    assert _receive_messages(aws_pipeline) == []
    assert _inventory_item(aws_pipeline)["reserved"] == Decimal("0")

    recovery = place_order.lambda_handler(
        _event(
            payload=payload,
            idempotency_key=key,
            headers={"Idempotency-Key": key, "X-Correlation-Id": "corr-e2e"},
        ),
        None,
    )
    recovery_body = _body(recovery)
    attempts.append(("recovery", recovery["statusCode"], recovery_body))
    assert recovery["statusCode"] == 200
    assert recovery_body["duplicate"] is True
    assert recovery_body["status"] == "queued"
    order_id = recovery_body["order_id"]
    assert attempts == [
        ("initial", 503, {"error": "service_unavailable"}),
        (
            "recovery",
            200,
            {
                "order_id": order_id,
                "status": "queued",
                "correlation_id": "corr-e2e",
                "duplicate": True,
            },
        ),
    ]
    assert calls["transact_write_items"] == 1
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1
    assert _receive_messages(aws_pipeline) == []

    outbox_item = _scan(aws_pipeline["outbox_table"])[0]
    published = outbox_publisher.lambda_handler(
        {"Records": [_dynamodb_record(outbox_item, event_id="outbox-e2e")]},
        None,
    )
    assert published == {"batchItemFailures": []}

    messages = _receive_messages(aws_pipeline)
    assert len(messages) == 1
    queued_order = aws_pipeline["table"].get_item(
        Key={"order_id": order_id}, ConsistentRead=True
    )["Item"]
    assert queued_order["status"] == "queued"

    processed = process_order.lambda_handler(_sqs_event(messages[0]), None)
    assert processed == {"batchItemFailures": []}
    aws_pipeline["sqs"].delete_message(
        QueueUrl=aws_pipeline["main_queue_url"],
        ReceiptHandle=messages[0]["ReceiptHandle"],
    )
    confirmed_order = aws_pipeline["table"].get_item(
        Key={"order_id": order_id}, ConsistentRead=True
    )["Item"]
    assert confirmed_order["status"] == "confirmed"
    assert confirmed_order["correlation_id"] == "corr-e2e"
    inventory_after = _inventory_item(aws_pipeline)
    assert inventory_after["available"] == Decimal("8")
    assert inventory_after["reserved"] == Decimal("2")

    notification_result = notify.lambda_handler(
        {
            "Records": [
                _dynamodb_record(
                    confirmed_order,
                    event_name="MODIFY",
                    old_item=queued_order,
                    event_id="notify-e2e",
                )
            ]
        },
        None,
    )
    assert notification_result == {"batchItemFailures": []}
    notifications = aws_pipeline["sqs"].receive_message(
        QueueUrl=aws_pipeline["verification_queue_url"],
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    ).get("Messages", [])
    assert len(notifications) == 1
    aws_pipeline["sqs"].delete_message(
        QueueUrl=aws_pipeline["verification_queue_url"],
        ReceiptHandle=notifications[0]["ReceiptHandle"],
    )
    envelope = json.loads(notifications[0]["Body"])
    message = json.loads(envelope["Message"])
    assert message["order_id"] == order_id
    assert message["customer_id"] == "C001"
    assert message["status"] == "confirmed"
    assert message["total"] == 40000.0
    assert envelope["MessageAttributes"]["correlation_id"]["Value"] == "corr-e2e"

    replay_after_processing = place_order.lambda_handler(
        _event(
            payload=payload,
            idempotency_key=key,
            headers={"Idempotency-Key": key, "X-Correlation-Id": "corr-late"},
        ),
        None,
    )
    assert replay_after_processing["statusCode"] == 200
    assert _body(replay_after_processing) == {
        "order_id": order_id,
        "status": "confirmed",
        "correlation_id": "corr-late",
        "duplicate": True,
    }
    assert calls["transact_write_items"] == 1
    assert len(_scan(aws_pipeline["table"])) == 1
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1
    assert _receive_messages(aws_pipeline) == []
    assert aws_pipeline["sqs"].receive_message(
        QueueUrl=aws_pipeline["verification_queue_url"],
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    ).get("Messages", []) == []
    assert _inventory_item(aws_pipeline) == inventory_after


def test_place_order_pre_commit_botocore_error_returns_503_and_same_key_retry_creates_one_order(
    aws_pipeline, monkeypatch
):
    _seed_inventory(aws_pipeline)
    real_client = place_order._client()
    calls = {"transact_write_items": 0}

    class TransientFailureClient:
        def transact_write_items(self, **kwargs):
            calls["transact_write_items"] += 1
            if calls["transact_write_items"] == 1:
                raise EndpointConnectionError(
                    endpoint_url="https://dynamodb.us-east-1.amazonaws.com"
                )
            return real_client.transact_write_items(**kwargs)

    monkeypatch.setattr(place_order, "_client", lambda: TransientFailureClient())
    key = "pre-commit-failure"

    failed = place_order.lambda_handler(_event(idempotency_key=key), None)
    assert failed["statusCode"] == 503
    assert _body(failed) == {"error": "service_unavailable"}
    assert calls["transact_write_items"] == 1
    _assert_no_records(aws_pipeline)
    assert _receive_messages(aws_pipeline) == []

    retry = place_order.lambda_handler(_event(idempotency_key=key), None)
    assert retry["statusCode"] == 202
    retry_body = _body(retry)
    assert retry_body["duplicate"] is False
    assert calls["transact_write_items"] == 2
    assert len(_scan(aws_pipeline["table"])) == 1
    assert _scan(aws_pipeline["table"])[0]["order_id"] == retry_body["order_id"]
    assert len(_scan(aws_pipeline["idempotency_table"])) == 1
    assert len(_scan(aws_pipeline["outbox_table"])) == 1
    assert _receive_messages(aws_pipeline) == []


@pytest.mark.parametrize(
    "failure_target",
    ["idempotency_read", "price_read"],
)
def test_place_order_botocore_error_returned_as_controlled_503(
    aws_pipeline, monkeypatch, failure_target
):
    _seed_inventory(aws_pipeline)

    def connection_error(*args, **kwargs):
        raise EndpointConnectionError(
            endpoint_url="https://dynamodb.us-east-1.amazonaws.com"
        )

    if failure_target == "idempotency_read":
        monkeypatch.setattr(place_order, "_get_idempotency_record", connection_error)
    else:
        monkeypatch.setattr(place_order, "get_unit_prices", connection_error)

    response = place_order.lambda_handler(_event(idempotency_key="read-failure"), None)

    assert response["statusCode"] == 503
    assert _body(response) == {"error": "service_unavailable"}
    _assert_no_records(aws_pipeline)
    assert _receive_messages(aws_pipeline) == []


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_event(subject=None), id="missing-authorizer"),
        pytest.param(
            {
                **_event(subject=None),
                "headers": {"Idempotency-Key": "idem-1", "Authorization": "Bearer forged"},
            },
            id="forged-authorization-header",
        ),
        pytest.param(
            {
                **_event(subject=None),
                "headers": {"Idempotency-Key": "idem-1", "X-Customer-Id": "C001"},
            },
            id="untrusted-customer-header",
        ),
        pytest.param(
            {
                **_event(subject=None),
                "requestContext": {
                    "http": {"method": "POST"},
                    "authorizer": {"jwt": {"claims": {}}},
                },
            },
            id="missing-sub-claim",
        ),
        pytest.param(
            {
                **_event(subject=None),
                "requestContext": {
                    "http": {"method": "POST"},
                    "authorizer": {"jwt": {"claims": {"sub": "  padded  "}}},
                },
            },
            id="invalid-sub-claim",
        ),
    ],
)
def test_place_order_requires_verified_jwt_subject(aws_pipeline, event):
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(event, None)

    assert response["statusCode"] == 401
    assert _body(response) == {"error": "unauthorized"}
    _assert_no_records(aws_pipeline)
    assert _receive_messages(aws_pipeline) == []


def test_place_order_same_idempotency_key_is_scoped_per_verified_customer(aws_pipeline):
    _seed_inventory(aws_pipeline)

    first = place_order.lambda_handler(
        _event(idempotency_key="shared-key", subject="subject-a"), None
    )
    second = place_order.lambda_handler(
        _event(idempotency_key="shared-key", subject="subject-b"), None
    )

    assert first["statusCode"] == 202
    assert second["statusCode"] == 202
    first_body = _body(first)
    second_body = _body(second)
    assert first_body["order_id"] != second_body["order_id"]
    assert first_body["duplicate"] is False
    assert second_body["duplicate"] is False

    orders = {item["order_id"]: item for item in _scan(aws_pipeline["table"])}
    assert len(orders) == 2
    assert orders[first_body["order_id"]]["owner_subject"] == "subject-a"
    assert orders[second_body["order_id"]]["owner_subject"] == "subject-b"
    first_key = place_order.derive_idempotency_key(SALE_ID, "subject-a", "shared-key")
    second_key = place_order.derive_idempotency_key(SALE_ID, "subject-b", "shared-key")
    assert first_key != second_key
    assert orders[first_body["order_id"]]["idempotency_key"] == first_key
    assert orders[second_body["order_id"]]["idempotency_key"] == second_key

    idempotency_items = _scan(aws_pipeline["idempotency_table"])
    assert len(idempotency_items) == 2
    by_key = {item["idempotency_key"]: item for item in idempotency_items}
    assert set(by_key) == {first_key, second_key}
    assert by_key[first_key]["client_idempotency_key"] == "shared-key"
    assert by_key[first_key]["owner_subject"] == "subject-a"
    assert by_key[second_key]["client_idempotency_key"] == "shared-key"
    assert by_key[second_key]["owner_subject"] == "subject-b"

    replay_a = place_order.lambda_handler(
        _event(idempotency_key="shared-key", subject="subject-a"), None
    )
    replay_b = place_order.lambda_handler(
        _event(idempotency_key="shared-key", subject="subject-b"), None
    )
    assert replay_a["statusCode"] == 200
    assert replay_b["statusCode"] == 200
    assert _body(replay_a)["order_id"] == first_body["order_id"]
    assert _body(replay_b)["order_id"] == second_body["order_id"]
    assert len(_scan(aws_pipeline["table"])) == 2
    assert len(_scan(aws_pipeline["idempotency_table"])) == 2
    assert len(_scan(aws_pipeline["outbox_table"])) == 2


def test_place_order_rejects_reused_legacy_record_without_owner_subject(aws_pipeline):
    _seed_inventory(aws_pipeline)
    derived_key = _derived_key("legacy-key")
    aws_pipeline["idempotency_table"].put_item(
        Item={
            "sale_id": SALE_ID,
            "idempotency_key": derived_key,
            "client_idempotency_key": "legacy-key",
            "order_id": "legacy-order",
            "request_hash": "legacy-hash",
            "created_at": 1,
            "expires_at": 9999999999,
        }
    )

    response = place_order.lambda_handler(_event(idempotency_key="legacy-key"), None)

    assert response["statusCode"] == 409
    assert _body(response) == {"error": "idempotency_conflict"}
    assert _scan(aws_pipeline["table"]) == []
    assert _scan(aws_pipeline["outbox_table"]) == []


def test_place_order_request_hash_includes_verified_subject(aws_pipeline):
    _seed_inventory(aws_pipeline)

    first = place_order.lambda_handler(
        _event(idempotency_key="hash-key", subject="subject-a"), None
    )
    second = place_order.lambda_handler(
        _event(idempotency_key="hash-key", subject="subject-b"), None
    )

    assert first["statusCode"] == 202
    assert second["statusCode"] == 202
    orders = {item["order_id"]: item for item in _scan(aws_pipeline["table"])}
    first_order = orders[_body(first)["order_id"]]
    second_order = orders[_body(second)["order_id"]]
    assert first_order["request_hash"] != second_order["request_hash"]
