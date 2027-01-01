"""Phase 6 integration tests for ``GET /orders/{order_id}``.

Uses moto-backed DynamoDB tables and API Gateway HTTP API v2 events matching
what API Gateway sends to the ``order_status`` Lambda.
"""
from __future__ import annotations

import json
from decimal import Decimal

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from handlers import order_status, process_order

DEFAULT_SUBJECT = "OWNER-1"
SENSITIVE_FIELDS = (
    "customer_id",
    "owner_subject",
    "correlation_id",
    "idempotency_key",
    "request_hash",
    "items",
    "total",
    "outbox_payload",
    "internal_error",
)


class _FakeTable:
    def __init__(self, response=None, error=None):
        self.response = {} if response is None else response
        self.error = error
        self.calls: list[dict] = []

    def get_item(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return self.response


def _authorizer(subject: str = DEFAULT_SUBJECT) -> dict:
    return {"jwt": {"claims": {"sub": subject}}}


def _event(
    order_id: object = "order-1",
    *,
    method: str = "GET",
    path_parameters: object = "default",
    raw_path: str | None = None,
    subject: str | None = DEFAULT_SUBJECT,
    headers: dict[str, str] | None = None,
) -> dict:
    if raw_path is None:
        raw_path = f"/orders/{order_id}" if order_id is not None else "/orders"
    request_context: dict = {"http": {"method": method, "path": raw_path}}
    if subject is not None:
        request_context["authorizer"] = _authorizer(subject)
    event = {
        "version": "2.0",
        "routeKey": "GET /orders/{order_id}",
        "rawPath": raw_path,
        "rawQueryString": "",
        "headers": headers
        if headers is not None
        else {"x-correlation-id": "corr-status"},
        "requestContext": request_context,
        "isBase64Encoded": False,
    }
    if path_parameters == "default":
        if order_id is not None:
            event["pathParameters"] = {"order_id": order_id}
    elif path_parameters is not None:
        event["pathParameters"] = path_parameters
    return event


def _body(response: dict) -> dict:
    return json.loads(response["body"])


def _flash_order(
    order_id: str = "order-1",
    *,
    status: str = "queued",
    sale_id: str = "sale-1",
    failure_reason: str | None = None,
    created_at: object = Decimal("1700000000"),
    updated_at: object = Decimal("1700000010"),
    owner_subject: str | None = DEFAULT_SUBJECT,
    **extra: object,
) -> dict:
    order = {
        "order_id": order_id,
        "sale_id": sale_id,
        "customer_id": "CUSTOMER-SECRET-123",
        "owner_subject": owner_subject,
        "items": [
            {
                "sku": "PHONE-001",
                "quantity": Decimal("2"),
                "unit_price": Decimal("20.00"),
                "line_total": Decimal("40.00"),
            }
        ],
        "total": Decimal("40.00"),
        "correlation_id": "CORRELATION-SECRET-456",
        "request_hash": "REQUEST-HASH-SECRET-789",
        "idempotency_key": "IDEMPOTENCY-SECRET-ABC",
        "status": status,
        "created_at": created_at,
        "updated_at": updated_at,
    }
    if failure_reason is not None:
        order["failure_reason"] = failure_reason
    order.update(extra)
    return order


def _legacy_order(order_id: str = "legacy-order-1") -> dict:
    return {
        "order_id": order_id,
        "customer_id": "LEGACY-CUSTOMER-SECRET",
        "items": [
            {
                "sku": "SKU-1",
                "quantity": Decimal("2"),
                "unit_price": Decimal("10.0"),
            }
        ],
        "total": Decimal("20.0"),
        "correlation_id": "LEGACY-CORRELATION-SECRET",
        "status": "confirmed",
        "created_at": Decimal("1700000000"),
    }


def _assert_no_store(response: dict) -> None:
    assert response["headers"]["Content-Type"] == "application/json"
    assert response["headers"]["Cache-Control"] == "no-store"


def _patch_table(monkeypatch, table) -> None:
    monkeypatch.setattr(order_status, "_table", lambda: table)


# ---------------------------------------------------------------------------
# Status responses and response contract
# ---------------------------------------------------------------------------


def test_queued_order_returns_allowlisted_status(aws_pipeline):
    table = aws_pipeline["table"]
    table.put_item(Item=_flash_order())
    before = table.scan()["Items"]

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    _assert_no_store(response)
    assert _body(response) == {
        "order_id": "order-1",
        "sale_id": "sale-1",
        "status": "queued",
        "created_at": 1700000000,
        "updated_at": 1700000010,
    }
    assert table.scan()["Items"] == before


def test_confirmed_order_returns_confirmed_status(aws_pipeline):
    aws_pipeline["table"].put_item(Item=_flash_order(status="confirmed"))

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    _assert_no_store(response)
    assert _body(response) == {
        "order_id": "order-1",
        "sale_id": "sale-1",
        "status": "confirmed",
        "created_at": 1700000000,
        "updated_at": 1700000010,
    }


def test_rejected_out_of_stock_order_returns_reason(aws_pipeline):
    aws_pipeline["table"].put_item(
        Item=_flash_order(
            status="rejected_out_of_stock",
            failure_reason="out_of_stock",
        )
    )

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    _assert_no_store(response)
    assert _body(response) == {
        "order_id": "order-1",
        "sale_id": "sale-1",
        "status": "rejected_out_of_stock",
        "created_at": 1700000000,
        "updated_at": 1700000010,
        "failure_reason": "out_of_stock",
    }


def test_rejected_price_changed_order_returns_reason(aws_pipeline):
    aws_pipeline["table"].put_item(
        Item=_flash_order(
            status="rejected_price_changed",
            failure_reason="price_changed",
        )
    )

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    _assert_no_store(response)
    assert _body(response) == {
        "order_id": "order-1",
        "sale_id": "sale-1",
        "status": "rejected_price_changed",
        "created_at": 1700000000,
        "updated_at": 1700000010,
        "failure_reason": "price_changed",
    }


def test_legacy_confirmed_order_is_not_publicly_retrievable(aws_pipeline):
    aws_pipeline["table"].put_item(Item=_legacy_order())

    response = order_status.lambda_handler(_event("legacy-order-1"), None)

    assert response["statusCode"] == 404
    _assert_no_store(response)
    assert _body(response) == {"error": "order_not_found"}
    assert "LEGACY" not in response["body"]


def test_optional_timestamps_are_included_only_when_present():
    item = _flash_order(
        status="confirmed",
        confirmed_at=Decimal("1700000020"),
        rejected_at=Decimal("1700000030"),
    )
    table = _FakeTable({"Item": item})
    with pytest.MonkeyPatch.context() as patcher:
        _patch_table(patcher, table)
        response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    body = _body(response)
    assert body["confirmed_at"] == 1700000020
    assert body["rejected_at"] == 1700000030


def test_minimal_stored_order_does_not_assume_timestamps_exist():
    item = {
        "order_id": "order-1",
        "status": "queued",
        "owner_subject": DEFAULT_SUBJECT,
    }
    table = _FakeTable({"Item": item})
    with pytest.MonkeyPatch.context() as patcher:
        _patch_table(patcher, table)
        response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    assert _body(response) == {"order_id": "order-1", "status": "queued"}


def test_response_does_not_leak_sensitive_fields(aws_pipeline):
    record = _flash_order(
        status="rejected_price_changed",
        failure_reason="price_changed",
        outbox_payload="OUTBOX-PAYLOAD-SECRET",
        internal_error="AWS-INTERNAL-SECRET",
    )
    aws_pipeline["table"].put_item(Item=record)

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    body = _body(response)
    assert set(body) <= {
        "order_id",
        "sale_id",
        "status",
        "created_at",
        "updated_at",
        "confirmed_at",
        "rejected_at",
        "failure_reason",
    }
    raw_body = response["body"]
    for field in SENSITIVE_FIELDS:
        assert field not in body
        assert field not in raw_body
    for secret in (
        "CUSTOMER-SECRET-123",
        "CORRELATION-SECRET-456",
        "REQUEST-HASH-SECRET-789",
        "IDEMPOTENCY-SECRET-ABC",
        "OUTBOX-PAYLOAD-SECRET",
        "AWS-INTERNAL-SECRET",
        "PHONE-001",
    ):
        assert secret not in raw_body


def test_decimal_timestamps_serialize_as_json_integers(aws_pipeline):
    aws_pipeline["table"].put_item(
        Item=_flash_order(
            created_at=Decimal("1700000000"),
            updated_at=Decimal("1700000010"),
        )
    )

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == 200
    body = _body(response)
    assert body["created_at"] == 1700000000
    assert body["updated_at"] == 1700000010
    assert isinstance(body["created_at"], int)
    assert isinstance(body["updated_at"], int)
    assert "Decimal" not in response["body"]


# ---------------------------------------------------------------------------
# Not found, malformed identifiers, methods, and event parsing
# ---------------------------------------------------------------------------


def test_unknown_order_returns_404_with_no_store(aws_pipeline):
    response = order_status.lambda_handler(_event("missing-order"), None)

    assert response["statusCode"] == 404
    _assert_no_store(response)
    assert _body(response) == {"error": "order_not_found"}


def test_missing_order_record_returns_404_and_uses_consistent_read(monkeypatch):
    table = _FakeTable({})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(_event("order-1"), None)

    assert response["statusCode"] == 404
    _assert_no_store(response)
    assert _body(response) == {"error": "order_not_found"}
    assert table.calls == [
        {"Key": {"order_id": "order-1"}, "ConsistentRead": True}
    ]


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_event(order_id=""), id="empty-order-id"),
        pytest.param(_event(order_id="   "), id="blank-order-id"),
        pytest.param(_event(order_id=123), id="non-string-order-id"),
        pytest.param(_event(order_id="x" * 2049), id="oversized-order-id"),
        pytest.param(_event(order_id="é" * 1025), id="oversized-multibyte-order-id"),
        pytest.param(_event(order_id="bad/id"), id="slash-in-order-id"),
        pytest.param(_event(order_id="bad\nid"), id="control-character-order-id"),
        pytest.param(
            _event(
                order_id="order-1",
                path_parameters={},
                raw_path="/orders",
            ),
            id="missing-order-id-path",
        ),
        pytest.param(
            _event(
                order_id=None,
                path_parameters=None,
                raw_path="/orders/",
            ),
            id="empty-raw-path-id",
        ),
        pytest.param(
            _event(
                order_id=None,
                path_parameters=None,
                raw_path="/orders/a/b",
            ),
            id="extra-path-segment",
        ),
        pytest.param(
            _event(
                order_id=None,
                path_parameters=None,
                raw_path="/orders/a%2Fb",
            ),
            id="encoded-slash",
        ),
        pytest.param(
            _event(
                order_id=None,
                path_parameters=None,
                raw_path="/wrong-prefix/order-1",
            ),
            id="wrong-path-prefix",
        ),
    ],
)
def test_invalid_order_id_returns_400_without_database_call(event, monkeypatch):
    table = _FakeTable({})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(event, None)

    assert response["statusCode"] == 400
    _assert_no_store(response)
    body = _body(response)
    assert isinstance(body.get("errors"), list)
    assert any("order_id" in error for error in body["errors"])
    assert table.calls == []


def test_non_object_event_returns_400():
    response = order_status.lambda_handler("not-an-event", None)

    assert response["statusCode"] == 400
    _assert_no_store(response)
    assert "errors" in _body(response)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
def test_unsupported_http_methods_return_405_without_database_call(method, monkeypatch):
    table = _FakeTable({})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(_event(method=method), None)

    assert response["statusCode"] == 405
    _assert_no_store(response)
    assert response["headers"]["Allow"] == "GET"
    assert _body(response) == {"error": "method_not_allowed"}
    assert table.calls == []


def test_api_gateway_v2_event_parsing_prefers_path_parameters(aws_pipeline):
    table = aws_pipeline["table"]
    table.put_item(Item=_flash_order("order-1"))
    table.put_item(Item=_flash_order("order-2"))

    event = _event(
        path_parameters={"order_id": "order-1"},
        raw_path="/orders/order-2",
    )
    response = order_status.lambda_handler(event, None)

    assert response["statusCode"] == 200
    assert _body(response)["order_id"] == "order-1"


def test_api_gateway_v2_raw_path_fallback_decodes_identifier(aws_pipeline):
    aws_pipeline["table"].put_item(Item=_flash_order("order 1"))

    event = _event(
        order_id="order 1",
        path_parameters=None,
        raw_path="/orders/order%201",
    )
    response = order_status.lambda_handler(event, None)

    assert response["statusCode"] == 200
    assert _body(response)["order_id"] == "order 1"


def test_strongly_consistent_read_is_requested(monkeypatch):
    table = _FakeTable({"Item": _flash_order()})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(_event("order-1"), None)

    assert response["statusCode"] == 200
    assert len(table.calls) == 1
    assert table.calls[0]["Key"] == {"order_id": "order-1"}
    assert table.calls[0]["ConsistentRead"] is True


# ---------------------------------------------------------------------------
# Malformed stored records and safe failure handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "item",
    [
        pytest.param(["not-an-object"], id="non-object-item"),
        pytest.param({"status": "queued"}, id="missing-stored-order-id"),
        pytest.param(
            {"order_id": "other-order", "status": "confirmed"},
            id="mismatched-stored-order-id",
        ),
        pytest.param({"order_id": "order-1"}, id="missing-status"),
        pytest.param(
            {"order_id": "order-1", "status": 123},
            id="non-string-status",
        ),
        pytest.param(
            {"order_id": "order-1", "status": "processing"},
            id="unsupported-status",
        ),
        pytest.param(
            {"order_id": "order-1", "status": "queued", "sale_id": ""},
            id="blank-sale-id",
        ),
        pytest.param(
            {"order_id": "order-1", "status": "queued", "sale_id": 123},
            id="non-string-sale-id",
        ),
        pytest.param(
            {"order_id": "order-1", "status": "queued", "created_at": "1700000000"},
            id="string-created-at",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "status": "queued",
                "updated_at": Decimal("1700000000.5"),
            },
            id="fractional-updated-at",
        ),
        pytest.param(
            {"order_id": "order-1", "status": "queued", "created_at": -1},
            id="negative-created-at",
        ),
        pytest.param(
            {"order_id": "order-1", "status": "queued", "created_at": True},
            id="bool-created-at",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "status": "queued",
                "confirmed_at": Decimal("NaN"),
            },
            id="non-finite-confirmed-at",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "status": "rejected_out_of_stock",
                "failure_reason": "",
            },
            id="blank-failure-reason",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "status": "rejected_out_of_stock",
                "failure_reason": 123,
            },
            id="non-string-failure-reason",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "status": "rejected_out_of_stock",
                "failure_reason": "unknown_reason",
            },
            id="unknown-failure-reason",
        ),
        pytest.param(
            {
                "order_id": "order-1",
                "status": "rejected_price_changed",
                "failure_reason": " out_of_stock ",
            },
            id="padded-failure-reason",
        ),
    ],
)
def test_malformed_stored_order_returns_generic_500(item, monkeypatch):
    if isinstance(item, dict):
        item = {**item, "owner_subject": DEFAULT_SUBJECT}
    table = _FakeTable({"Item": item})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(_event("order-1"), None)

    assert response["statusCode"] == 500
    _assert_no_store(response)
    assert _body(response) == {"error": "internal_error"}
    assert "CUSTOMER-SECRET" not in response["body"]
    assert "Decimal" not in response["body"]
    assert "NaN" not in response["body"]


def test_malformed_stored_order_in_real_table_returns_generic_500(aws_pipeline):
    aws_pipeline["table"].put_item(
        Item={
            "order_id": "order-1",
            "status": "processing",
            "customer_id": "SECRET",
            "owner_subject": DEFAULT_SUBJECT,
        }
    )

    response = order_status.lambda_handler(_event("order-1"), None)

    assert response["statusCode"] == 500
    _assert_no_store(response)
    assert _body(response) == {"error": "internal_error"}
    assert "SECRET" not in response["body"]


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_body"),
    [
        pytest.param(
            ClientError(
                {
                    "Error": {
                        "Code": "InternalServerError",
                        "Message": "SECRET AWS detailed exception message",
                    }
                },
                "GetItem",
            ),
            503,
            {"error": "service_unavailable"},
            id="client-error",
        ),
        pytest.param(
            EndpointConnectionError(
                endpoint_url="https://secret-internal.amazonaws.com"
            ),
            503,
            {"error": "service_unavailable"},
            id="endpoint-connection-error",
        ),
        pytest.param(
            RuntimeError("SECRET unexpected runtime detail"),
            500,
            {"error": "internal_error"},
            id="unexpected-error",
        ),
    ],
)
def test_database_failures_are_safe_and_do_not_expose_exceptions(
    error, expected_status, expected_body, monkeypatch
):
    table = _FakeTable(error=error)
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(_event(), None)

    assert response["statusCode"] == expected_status
    _assert_no_store(response)
    assert _body(response) == expected_body
    assert "SECRET" not in response["body"]
    assert "secret-internal" not in response["body"]
    assert "RuntimeError" not in response["body"]
    assert "InternalServerError" not in response["body"]
    assert table.calls == [
        {"Key": {"order_id": "order-1"}, "ConsistentRead": True}
    ]


# ---------------------------------------------------------------------------
# Existing processing regression
# ---------------------------------------------------------------------------


def test_existing_legacy_process_order_remains_unchanged_with_status_api(aws_pipeline):
    order_id = "legacy-order-1"
    legacy_message = {
        "order_id": order_id,
        "customer_id": "cust-legacy",
        "items": [{"sku": "SKU-1", "quantity": 2, "unit_price": 10.0}],
        "total": 20.0,
        "correlation_id": "corr-legacy",
    }
    event = {
        "Records": [
            {
                "messageId": "m1",
                "body": json.dumps(legacy_message),
                "receiptHandle": "rh1",
            }
        ]
    }

    result = process_order.lambda_handler(event, None)
    assert result == {"batchItemFailures": []}

    stored = aws_pipeline["table"].get_item(
        Key={"order_id": order_id}, ConsistentRead=True
    )["Item"]
    assert stored["status"] == "confirmed"
    assert stored["customer_id"] == "cust-legacy"
    assert stored["total"] == Decimal("20.0")
    assert "updated_at" not in stored

    response = order_status.lambda_handler(_event(order_id), None)

    assert response["statusCode"] == 404
    _assert_no_store(response)
    assert _body(response) == {"error": "order_not_found"}


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_event(subject=None), id="missing-authorizer"),
        pytest.param(
            {
                **_event(subject=None),
                "headers": {
                    "x-correlation-id": "corr-status",
                    "Authorization": "Bearer forged",
                    "X-Customer-Id": DEFAULT_SUBJECT,
                },
            },
            id="untrusted-headers-only",
        ),
        pytest.param(
            {
                **_event(subject=None),
                "requestContext": {
                    "http": {"method": "GET", "path": "/orders/order-1"},
                    "authorizer": {"jwt": {"claims": {}}},
                },
            },
            id="missing-sub",
        ),
        pytest.param(
            {
                **_event(subject=None),
                "requestContext": {
                    "http": {"method": "GET", "path": "/orders/order-1"},
                    "authorizer": {"jwt": {"claims": {"sub": ""}}},
                },
            },
            id="blank-sub",
        ),
        pytest.param(
            {
                **_event(subject=None),
                "requestContext": {
                    "http": {"method": "GET", "path": "/orders/order-1"},
                    "authorizer": {"jwt": {"claims": {"sub": 123}}},
                },
            },
            id="non-string-sub",
        ),
    ],
)
def test_order_status_requires_verified_jwt_subject(event, monkeypatch):
    table = _FakeTable({"Item": _flash_order()})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(event, None)

    assert response["statusCode"] == 401
    _assert_no_store(response)
    assert _body(response) == {"error": "unauthorized"}
    assert table.calls == []


def test_owner_can_read_own_order_and_non_owner_matches_unknown_404(aws_pipeline):
    aws_pipeline["table"].put_item(Item=_flash_order("owned-order"))

    owner_response = order_status.lambda_handler(_event("owned-order"), None)
    assert owner_response["statusCode"] == 200
    assert _body(owner_response)["order_id"] == "owned-order"

    other_response = order_status.lambda_handler(
        _event("owned-order", subject="OTHER-CUSTOMER"), None
    )
    unknown_response = order_status.lambda_handler(
        _event("missing-order", subject="OTHER-CUSTOMER"), None
    )

    assert other_response["statusCode"] == 404
    assert unknown_response["statusCode"] == 404
    assert other_response["body"] == unknown_response["body"] == '{"error": "order_not_found"}'
    assert other_response["headers"] == unknown_response["headers"]
    assert "owned-order" not in other_response["body"]


def test_legacy_unowned_order_404_matches_unknown_order_response(aws_pipeline):
    aws_pipeline["table"].put_item(Item=_legacy_order("legacy-order-1"))

    legacy_response = order_status.lambda_handler(
        _event("legacy-order-1", subject="LEGACY-CUSTOMER-SECRET"), None
    )
    unknown_response = order_status.lambda_handler(
        _event("does-not-exist", subject="LEGACY-CUSTOMER-SECRET"), None
    )

    assert legacy_response["statusCode"] == 404
    assert legacy_response["body"] == unknown_response["body"]
    assert legacy_response["headers"] == unknown_response["headers"]
    assert "LEGACY" not in legacy_response["body"]


@pytest.mark.parametrize(
    "stored_owner",
    [
        pytest.param(None, id="missing-owner-subject"),
        pytest.param("", id="blank-owner-subject"),
        pytest.param(123, id="non-string-owner-subject"),
        pytest.param("OWNER-2", id="different-owner-subject"),
    ],
)
def test_order_without_matching_owner_subject_is_not_found(monkeypatch, stored_owner):
    item = _flash_order()
    if stored_owner is None:
        item.pop("owner_subject")
    else:
        item["owner_subject"] = stored_owner
    table = _FakeTable({"Item": item})
    _patch_table(monkeypatch, table)

    response = order_status.lambda_handler(_event("order-1"), None)

    assert response["statusCode"] == 404
    _assert_no_store(response)
    assert _body(response) == {"error": "order_not_found"}


def test_order_status_ignores_body_and_arbitrary_headers_for_identity(aws_pipeline):
    aws_pipeline["table"].put_item(Item=_flash_order("owned-order"))

    event = _event(
        "owned-order",
        subject="OWNER-1",
        headers={
            "x-correlation-id": "corr-status",
            "X-Customer-Id": "OWNER-2",
            "X-Forwarded-User": "OWNER-2",
        },
    )
    event["body"] = json.dumps({"customer_id": "OWNER-2", "owner_subject": "OWNER-2"})

    response = order_status.lambda_handler(event, None)

    assert response["statusCode"] == 200
    assert _body(response)["order_id"] == "owned-order"

    spoofed = _event("owned-order", subject="OWNER-2", headers={"X-Customer-Id": "OWNER-1"})
    spoofed["body"] = json.dumps({"customer_id": "OWNER-1"})
    denied = order_status.lambda_handler(spoofed, None)
    assert denied["statusCode"] == 404
    assert _body(denied) == {"error": "order_not_found"}
