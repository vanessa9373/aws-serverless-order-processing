"""Integration tests for business-metric emission on order paths."""
from __future__ import annotations

import json
from decimal import Decimal

import pytest

from handlers import place_order, process_order

SALE_ID = "sale-1"
SUBJECT = "C001"


def _recorded_metrics(monkeypatch):
    calls = []

    def fake_emit(name, value=1, *, outcome=None, unit="Count"):
        calls.append((name, value, outcome, unit))

    monkeypatch.setattr(place_order, "emit_business_metric", fake_emit)
    monkeypatch.setattr(process_order, "emit_business_metric", fake_emit)
    return calls


def _seed_inventory(aws_pipeline, *, available=10, unit_price="20.00"):
    aws_pipeline["inventory_table"].put_item(
        Item={
            "sale_id": SALE_ID,
            "sku": "PHONE-001",
            "total_stock": Decimal(10),
            "available": Decimal(available),
            "reserved": Decimal(0),
            "unit_price": Decimal(unit_price),
            "updated_at": 1000,
        }
    )


def _place_event(
    idempotency_key="idem-1",
    *,
    quantity=2,
    subject=SUBJECT,
    include_auth=True,
):
    request_context = {"http": {"method": "POST"}}
    if include_auth:
        request_context["authorizer"] = {
            "jwt": {"claims": {"sub": subject}}
        }
    return {
        "rawPath": f"/sales/{SALE_ID}/orders",
        "pathParameters": {"sale_id": SALE_ID},
        "headers": {"Idempotency-Key": idempotency_key},
        "body": json.dumps(
            {"items": [{"sku": "PHONE-001", "quantity": quantity}]}
        ),
        "requestContext": request_context,
    }


def _flash_message(order_id="order-1", *, quantity=2, unit_price="20.00"):
    price = Decimal(unit_price)
    line_total = price * quantity
    return {
        "order_id": order_id,
        "sale_id": SALE_ID,
        "customer_id": SUBJECT,
        "items": [
            {
                "sku": "PHONE-001",
                "quantity": quantity,
                "unit_price": format(price, "f"),
                "line_total": format(line_total, "f"),
            }
        ],
        "total": format(line_total, "f"),
        "correlation_id": "corr-metrics",
        "request_hash": "a" * 64,
        "idempotency_key": f"idem-{order_id}",
    }


def _seed_order(aws_pipeline, order_id="order-1", *, quantity=2, unit_price="20.00"):
    price = Decimal(unit_price)
    line_total = price * quantity
    aws_pipeline["table"].put_item(
        Item={
            "order_id": order_id,
            "sale_id": SALE_ID,
            "customer_id": SUBJECT,
            "owner_subject": SUBJECT,
            "items": [
                {
                    "sku": "PHONE-001",
                    "quantity": Decimal(quantity),
                    "unit_price": price,
                    "line_total": line_total,
                }
            ],
            "total": line_total,
            "correlation_id": "corr-metrics",
            "request_hash": "a" * 64,
            "idempotency_key": f"idem-{order_id}",
            "status": "queued",
            "created_at": 1000,
            "updated_at": 1000,
        }
    )


def _sqs_event(message_id, payload):
    return {
        "Records": [
            {
                "messageId": message_id,
                "body": json.dumps(payload),
                "receiptHandle": f"receipt-{message_id}",
            }
        ]
    }


def _emf_lines(output: str) -> list[str]:
    return [line for line in output.splitlines() if '"_aws"' in line]


def test_place_order_emits_submitted_duplicate_and_conflict_metrics(
    aws_pipeline, monkeypatch
):
    metrics = _recorded_metrics(monkeypatch)
    _seed_inventory(aws_pipeline)

    first = place_order.lambda_handler(_place_event("idem-key"), None)
    assert first["statusCode"] == 202
    assert metrics == [("OrdersSubmitted", 1, None, "Count")]

    replay = place_order.lambda_handler(_place_event("idem-key"), None)
    assert replay["statusCode"] == 200
    assert metrics[-1] == ("DuplicateOrderReplays", 1, None, "Count")
    assert len(metrics) == 2

    conflict = place_order.lambda_handler(
        _place_event("idem-key", quantity=3), None
    )
    assert conflict["statusCode"] == 409
    assert metrics[-1] == ("IdempotencyConflicts", 1, None, "Count")
    assert len(metrics) == 3


def test_place_order_failures_do_not_emit_business_metrics(aws_pipeline, monkeypatch):
    metrics = _recorded_metrics(monkeypatch)
    _seed_inventory(aws_pipeline)

    invalid = place_order.lambda_handler(_place_event("bad", quantity=0), None)
    assert invalid["statusCode"] == 400
    unauthenticated = place_order.lambda_handler(
        _place_event("bad", include_auth=False), None
    )
    assert unauthenticated["statusCode"] == 401
    assert metrics == []


def test_place_order_emf_event_has_only_bounded_dimensions(
    aws_pipeline, monkeypatch, capsys
):
    monkeypatch.setenv("ENVIRONMENT", "prod-test")
    monkeypatch.setenv("METRICS_NAMESPACE", "Test/Business")
    _seed_inventory(aws_pipeline)

    response = place_order.lambda_handler(_place_event("emf-key"), None)
    assert response["statusCode"] == 202
    order_id = json.loads(response["body"])["order_id"]

    output = capsys.readouterr().out
    emf_lines = _emf_lines(output)
    assert len(emf_lines) == 1
    event = json.loads(emf_lines[0])
    assert event["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "Test/Business"
    assert event["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [["Environment"]]
    assert event["Environment"] == "prod-test"
    assert event["OrdersSubmitted"] == 1
    for forbidden in (
        "order_id",
        "customer_id",
        "sale_id",
        "C001",
        order_id,
        "correlation_id",
        "email",
        "phone",
        "address",
    ):
        assert forbidden not in emf_lines[0]


def test_process_order_emits_confirmed_rejection_and_dedupes_replays(
    aws_pipeline, monkeypatch
):
    metrics = _recorded_metrics(monkeypatch)

    # Confirmed path.
    _seed_order(aws_pipeline, "order-ok", quantity=2, unit_price="20.00")
    _seed_inventory(aws_pipeline, available=10, unit_price="20.00")
    payload = _flash_message("order-ok", quantity=2, unit_price="20.00")
    result = process_order.lambda_handler(
        _sqs_event("msg-ok", payload), None
    )
    assert result == {"batchItemFailures": []}
    assert metrics == [("OrdersConfirmed", 1, None, "Count")]

    # Retry of an already-finalized order is a no-op and emits nothing extra.
    replay = process_order.lambda_handler(
        _sqs_event("msg-ok", payload), None
    )
    assert replay == {"batchItemFailures": []}
    assert metrics == [("OrdersConfirmed", 1, None, "Count")]

    # Out-of-stock path.
    _seed_order(aws_pipeline, "order-oos", quantity=2, unit_price="20.00")
    _seed_inventory(aws_pipeline, available=0, unit_price="20.00")
    oos = process_order.lambda_handler(
        _sqs_event(
            "msg-oos",
            _flash_message("order-oos", quantity=2, unit_price="20.00"),
        ),
        None,
    )
    assert oos == {"batchItemFailures": []}
    assert metrics[-1] == ("OrderRejections", 1, "out_of_stock", "Count")

    # Price-changed path.
    _seed_order(aws_pipeline, "order-price", quantity=2, unit_price="20.00")
    _seed_inventory(aws_pipeline, available=10, unit_price="25.00")
    price_changed = process_order.lambda_handler(
        _sqs_event(
            "msg-price",
            _flash_message("order-price", quantity=2, unit_price="20.00"),
        ),
        None,
    )
    assert price_changed == {"batchItemFailures": []}
    assert metrics[-1] == ("OrderRejections", 1, "price_changed", "Count")
    assert len(metrics) == 3


def test_process_order_retryable_failure_emits_no_business_metric(
    aws_pipeline, monkeypatch
):
    metrics = _recorded_metrics(monkeypatch)

    malformed = {"order_id": "bad", "sale_id": SALE_ID, "customer_id": SUBJECT}
    result = process_order.lambda_handler(
        _sqs_event("msg-bad", malformed), None
    )
    assert result == {"batchItemFailures": [{"itemIdentifier": "msg-bad"}]}
    assert metrics == []


def test_process_order_legacy_confirmation_emits_confirmed_metric_once(
    aws_pipeline, monkeypatch
):
    metrics = _recorded_metrics(monkeypatch)
    legacy_payload = {
        "order_id": "legacy-1",
        "customer_id": SUBJECT,
        "items": [
            {"sku": "PHONE-001", "quantity": 1, "unit_price": 20.0}
        ],
        "total": 20.0,
        "correlation_id": "corr-legacy",
    }

    first = process_order.lambda_handler(
        _sqs_event("msg-legacy", legacy_payload), None
    )
    assert first == {"batchItemFailures": []}
    assert metrics == [("OrdersConfirmed", 1, None, "Count")]

    replay = process_order.lambda_handler(
        _sqs_event("msg-legacy", legacy_payload), None
    )
    assert replay == {"batchItemFailures": []}
    assert metrics == [("OrdersConfirmed", 1, None, "Count")]


def test_process_order_rejection_emf_event_has_outcome_dimension(
    aws_pipeline, monkeypatch, capsys
):
    monkeypatch.setenv("ENVIRONMENT", "prod-test")
    monkeypatch.setenv("METRICS_NAMESPACE", "Test/Business")
    _seed_order(aws_pipeline, "order-oos", quantity=2, unit_price="20.00")
    _seed_inventory(aws_pipeline, available=0, unit_price="20.00")

    result = process_order.lambda_handler(
        _sqs_event(
            "msg-oos",
            _flash_message("order-oos", quantity=2, unit_price="20.00"),
        ),
        None,
    )
    assert result == {"batchItemFailures": []}

    output = capsys.readouterr().out
    emf_lines = _emf_lines(output)
    assert len(emf_lines) == 1
    event = json.loads(emf_lines[0])
    definition = event["_aws"]["CloudWatchMetrics"][0]
    assert definition["Namespace"] == "Test/Business"
    assert definition["Dimensions"] == [["Environment", "Outcome"]]
    assert definition["Metrics"] == [
        {"Name": "OrderRejections", "Unit": "Count"}
    ]
    assert event["Environment"] == "prod-test"
    assert event["Outcome"] == "out_of_stock"
    assert event["OrderRejections"] == 1
    for forbidden in (
        "order_id",
        "customer_id",
        "sale_id",
        "C001",
        "order-oos",
        "correlation_id",
        "email",
        "phone",
        "address",
    ):
        assert forbidden not in emf_lines[0]


@pytest.mark.parametrize(
    ("path", "expected_metric"),
    [
        ("confirmed", "OrdersConfirmed"),
        ("out_of_stock", "OrderRejections"),
        ("price_changed", "OrderRejections"),
    ],
)
def test_business_metric_emission_is_isolated_from_lambda_logging(
    aws_pipeline, monkeypatch, capsys, path, expected_metric
):
    monkeypatch.setenv("ENVIRONMENT", "prod-test")
    monkeypatch.setenv("METRICS_NAMESPACE", "Test/Business")
    order_id = f"order-{path}"
    _seed_order(aws_pipeline, order_id, quantity=2, unit_price="20.00")
    if path == "confirmed":
        _seed_inventory(aws_pipeline, available=10, unit_price="20.00")
    elif path == "out_of_stock":
        _seed_inventory(aws_pipeline, available=0, unit_price="20.00")
    else:
        _seed_inventory(aws_pipeline, available=10, unit_price="25.00")

    process_order.lambda_handler(
        _sqs_event(
            "msg-1",
            _flash_message(order_id, quantity=2, unit_price="20.00"),
        ),
        None,
    )

    emf_lines = _emf_lines(capsys.readouterr().out)
    assert len(emf_lines) == 1
    event = json.loads(emf_lines[0])
    assert expected_metric in event
    assert event[expected_metric] == 1
