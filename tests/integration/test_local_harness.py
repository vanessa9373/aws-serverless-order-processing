"""Integration tests for the Phase 7 local FlashRush harness and CLIs.

These tests run the real Lambda handlers against an in-process Moto topology
behind the loopback-only HTTP harness. Nothing here talks to AWS.
"""
from __future__ import annotations

import functools
import importlib.util
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = ROOT_DIR / "scripts"
SKU = "SKU-1"
SALE_ID = "sale-local-test"
PRICE = "19.99"
TERMINAL_STATUSES = {"confirmed", "rejected_out_of_stock", "rejected_price_changed"}

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@functools.cache
def _load_script(name: str):
    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"phase7_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def local_api_server():
    return _load_script("local_api_server")


def _http_json(
    method: str,
    url: str,
    payload: object | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict, dict[str, str]]:
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            body = json.loads(raw) if raw.strip() else {}
            return int(response.status), body, dict(response.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            body = {"raw": raw}
        return int(exc.code), body, dict(exc.headers.items())


@pytest.fixture
def running_harness(local_api_server):
    harness = local_api_server.LocalHarness(poll_interval=0.005)
    harness.start()
    server = local_api_server.create_http_server(harness, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield SimpleNamespace(
            harness=harness,
            server=server,
            thread=thread,
            base_url=server.base_url,
            module=local_api_server,
        )
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        harness.stop()


@pytest.fixture
def stalled_harness(local_api_server):
    """Harness with the pipeline worker disabled (async work stays pending)."""
    harness = local_api_server.LocalHarness(enable_worker=False, poll_interval=0.005)
    harness.start()
    server = local_api_server.create_http_server(harness, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        yield SimpleNamespace(
            harness=harness,
            server=server,
            thread=thread,
            base_url=server.base_url,
        )
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        harness.stop()


def _seed(base_url: str, sale_id: str = SALE_ID, sku: str = SKU, stock: int = 5) -> dict:
    status, body, _ = _http_json(
        "POST",
        f"{base_url}/_local/inventory",
        {
            "sale_id": sale_id,
            "items": [{"sku": sku, "stock": stock, "unit_price": PRICE}],
        },
    )
    assert status == 201, body
    return body


def _bearer(customer_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer local:{customer_id}"}


def _post_order(
    base_url: str,
    *,
    sale_id: str = SALE_ID,
    sku: str = SKU,
    customer_id: str = "customer-1",
    idempotency_key: str = "key-1",
    quantity: int = 1,
    payload_override: dict | None = None,
) -> tuple[int, dict]:
    payload = (
        payload_override
        if payload_override is not None
        else {"items": [{"sku": sku, "quantity": quantity}]}
    )
    status, body, _ = _http_json(
        "POST",
        f"{base_url}/sales/{sale_id}/orders",
        payload,
        headers={"Idempotency-Key": idempotency_key, **_bearer(customer_id)},
    )
    return status, body


def _get_order_status(
    base_url: str, order_id: str, customer_id: str = "customer-1"
) -> tuple[int, dict]:
    status, body, _ = _http_json(
        "GET",
        f"{base_url}/orders/{order_id}",
        headers=_bearer(customer_id),
    )
    return status, body


def _wait_for_terminal(
    base_url: str,
    order_id: str,
    *,
    customer_id: str = "customer-1",
    timeout: float = 10.0,
) -> dict:
    deadline = time.monotonic() + timeout
    last: tuple[int, dict] | None = None
    while time.monotonic() < deadline:
        status, body = _get_order_status(base_url, order_id, customer_id)
        last = (status, body)
        if status == 200 and body.get("status") in TERMINAL_STATUSES:
            return body
        time.sleep(0.02)
    raise AssertionError(f"order {order_id} did not reach terminal state: {last}")


def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError("condition was not met before timeout")


def _dynamodb_tables(harness) -> tuple:
    dynamodb = boto3.resource("dynamodb", region_name=harness.region)
    return (
        dynamodb.Table(harness.orders_table_name),
        dynamodb.Table(harness.inventory_table_name),
        dynamodb.Table(harness.idempotency_table_name),
        dynamodb.Table(harness.outbox_table_name),
    )


def _receive_notifications(harness) -> list[dict]:
    sqs = boto3.client("sqs", region_name=harness.region)
    response = sqs.receive_message(
        QueueUrl=harness.notification_queue_url,
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    )
    return response.get("Messages", [])


def test_server_startup_health_and_graceful_shutdown(local_api_server):
    harness = local_api_server.LocalHarness(poll_interval=0.005)
    harness.start()
    server = local_api_server.create_http_server(harness, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        status, body, _ = _http_json("GET", f"{server.base_url}/_local/health")
        assert status == 200
        assert body["status"] == "ok"
        assert body["service"] == "flashrush-local-harness"
        assert body["pipeline"]["pending_stream_events"] == 0

        with pytest.raises(ValueError):
            local_api_server.create_http_server(harness, host="0.0.0.0", port=0)

        status, body, _ = _http_json("POST", f"{server.base_url}/_local/shutdown")
        assert status == 202
        assert body == {"status": "shutting_down"}
        thread.join(timeout=5)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        harness.stop()
    assert not harness.is_running
    assert not harness.is_started


def test_http_routing_validation_and_seed_no_reset(running_harness):
    base_url = running_harness.base_url

    status, body, _ = _http_json("GET", f"{base_url}/_local/health")
    assert status == 200 and body["status"] == "ok"

    status, body, headers = _http_json("POST", f"{base_url}/_local/health")
    assert status == 405 and body == {"error": "method_not_allowed"}
    assert headers.get("Allow") == "GET"

    status, body, _ = _http_json("GET", f"{base_url}/_local/inventory")
    assert status == 405 and body["error"] == "method_not_allowed"

    status, body, _ = _http_json("POST", f"{base_url}/_local/inventory", [])
    assert status == 400 and "request body must be a JSON object" in body["errors"][0]

    status, body, _ = _http_json(
        "POST",
        f"{base_url}/_local/inventory",
        {
            "sale_id": SALE_ID,
            "items": [{"sku": SKU, "stock": 3, "unit_price": PRICE}],
        },
    )
    assert status == 201, body
    assert body["count"] == 1
    created = body["items"][0]
    assert created["total_stock"] == 3
    assert created["available"] == 3
    assert created["reserved"] == 0
    assert created["unit_price"] == PRICE

    status, body, _ = _http_json(
        "POST",
        f"{base_url}/_local/inventory",
        {
            "sale_id": SALE_ID,
            "items": [{"sku": SKU, "stock": 99, "unit_price": "1.00"}],
        },
    )
    assert status == 409
    assert body["error"] == "inventory_already_exists"

    status, body, _ = _http_json(
        "GET", f"{base_url}/sales/{SALE_ID}/inventory", headers=_bearer("customer-1")
    )
    assert status == 200, body
    items = body["items"]
    assert len(items) == 1
    assert items[0]["sku"] == SKU
    assert items[0]["total_stock"] == 3
    assert items[0]["available"] == 3
    assert items[0]["reserved"] == 0
    assert items[0]["unit_price"] == PRICE

    status, body, _ = _http_json(
        "GET", f"{base_url}/sales/missing-sale/inventory", headers=_bearer("customer-1")
    )
    assert status == 404 and body["error"] == "inventory_not_found"

    for method, path in (
        ("POST", f"/sales/{SALE_ID}/orders"),
        ("GET", "/orders/missing-order"),
        ("GET", f"/sales/{SALE_ID}/inventory"),
    ):
        payload = (
            {"items": [{"sku": SKU, "quantity": 1}]} if method == "POST" else None
        )
        unauthorized_status, unauthorized_body, _ = _http_json(
            method,
            f"{base_url}{path}",
            payload,
            headers={"Idempotency-Key": "missing-auth"},
        )
        assert unauthorized_status == 401
        assert unauthorized_body == {"error": "unauthorized"}

    for authorization in (
        "Basic Zm9vOmJhcg==",
        "Bearer not-local",
        "Bearer local:",
        "Bearer local: padded",
    ):
        unauthorized_status, unauthorized_body, _ = _http_json(
            "GET",
            f"{base_url}/orders/missing-order",
            headers={"Authorization": authorization},
        )
        assert unauthorized_status == 401
        assert unauthorized_body == {"error": "unauthorized"}

    status, body = _post_order(base_url, payload_override={"customer_id": "", "items": []})
    assert status == 400 and body["errors"]

    request = urllib.request.Request(
        f"{base_url}/sales/{SALE_ID}/orders",
        data=json.dumps(
            {"items": [{"sku": SKU, "quantity": 1}]}
        ).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer local:customer-1",
        },
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        _OPENER.open(request, timeout=10)
    assert exc_info.value.code == 400
    missing_key_body = json.loads(exc_info.value.read().decode("utf-8"))
    assert "Idempotency-Key header is required" in missing_key_body["errors"][0]

    status, body, _ = _http_json(
        "GET", f"{base_url}/sales/{SALE_ID}/orders", headers=_bearer("customer-1")
    )
    assert status == 405 and body["error"] == "method_not_allowed"

    status, body = _get_order_status(base_url, "missing-order")
    assert status == 404 and body["error"] == "order_not_found"

    status, body, _ = _http_json("POST", f"{base_url}/_local/verify", {})
    assert status == 400 and "sale_id is required" in body["errors"][0]

    status, body, _ = _http_json("GET", f"{base_url}/_local/stats")
    assert status == 200 and "sqs_batches" in body
    status, body, _ = _http_json("POST", f"{base_url}/_local/stats", {})
    assert status == 405 and body["error"] == "method_not_allowed"

    status, body, _ = _http_json("GET", f"{base_url}/not-a-route")
    assert status == 404 and body["error"] == "not_found"

    status, body, _ = _http_json("GET", f"{base_url}/_local/verify?sale_id=missing-sale")
    assert status == 404 and body["error"] == "inventory_not_found"


def test_full_lifecycle_outbox_sqs_status_and_notify(running_harness):
    base_url = running_harness.base_url
    harness = running_harness.harness
    _seed(base_url, stock=5)

    status, body = _post_order(
        base_url, customer_id="customer-lifecycle", idempotency_key="lifecycle-key"
    )
    assert status == 202, body
    assert body["status"] == "queued"
    assert body["duplicate"] is False
    order_id = body["order_id"]
    assert isinstance(order_id, str) and order_id

    final_status = _wait_for_terminal(
        base_url, order_id, customer_id="customer-lifecycle"
    )
    assert final_status["order_id"] == order_id
    assert final_status["status"] == "confirmed"
    assert final_status["sale_id"] == SALE_ID

    orders_table, inventory_table, idempotency_table, outbox_table = _dynamodb_tables(harness)
    order_item = orders_table.get_item(Key={"order_id": order_id}, ConsistentRead=True)["Item"]
    assert order_item["status"] == "confirmed"
    assert order_item["sale_id"] == SALE_ID
    assert order_item["customer_id"] == "customer-lifecycle"
    assert order_item["owner_subject"] == "customer-lifecycle"
    assert order_item["idempotency_key"] != "lifecycle-key"
    assert order_item["idempotency_key"].startswith("v1:")
    assert str(order_item["total"]) == PRICE

    idempotency_item = idempotency_table.get_item(
        Key={
            "sale_id": SALE_ID,
            "idempotency_key": order_item["idempotency_key"],
        },
        ConsistentRead=True,
    )["Item"]
    assert idempotency_item["order_id"] == order_id
    assert idempotency_item["client_idempotency_key"] == "lifecycle-key"
    assert idempotency_item["owner_subject"] == "customer-lifecycle"

    outbox_items = [
        item
        for item in outbox_table.scan().get("Items", [])
        if item.get("order_id") == order_id
    ]
    assert len(outbox_items) == 1
    assert outbox_items[0]["status"] == "PUBLISHED"
    assert outbox_items[0]["event_type"] == "ORDER_QUEUED"
    assert "published_at" in outbox_items[0]

    inventory_item = inventory_table.get_item(
        Key={"sale_id": SALE_ID, "sku": SKU}, ConsistentRead=True
    )["Item"]
    assert int(inventory_item["total_stock"]) == 5
    assert int(inventory_item["available"]) == 4
    assert int(inventory_item["reserved"]) == 1

    _wait_until(
        lambda: harness.pipeline_stats()["sqs_messages_deleted"] >= 1
        and harness.pipeline_stats()["stream_events_processed"]
        >= harness.pipeline_stats()["stream_events_emitted"]
    )
    stats = harness.pipeline_stats()
    assert stats["stream_events_emitted"] == 4
    assert stats["stream_events_processed"] == 4
    assert stats["outbox_batches"] >= 1
    assert stats["notify_batches"] >= 1
    assert stats["sqs_batches"] >= 1
    assert stats["sqs_messages_received"] >= 1
    assert stats["sqs_messages_deleted"] >= 1
    assert stats["sqs_messages_failed"] == 0
    assert stats["pipeline_errors"] == []

    sqs = boto3.client("sqs", region_name=harness.region)
    queue_check = sqs.receive_message(
        QueueUrl=harness.orders_queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0
    )
    assert queue_check.get("Messages", []) == []

    notification = None

    def _has_notification() -> bool:
        nonlocal notification
        for raw in _receive_notifications(harness):
            envelope = json.loads(raw["Body"])
            message = json.loads(envelope["Message"])
            if message.get("order_id") == order_id:
                notification = message
                return True
        return False

    _wait_until(_has_notification)
    assert notification == {
        "order_id": order_id,
        "customer_id": "customer-lifecycle",
        "total": 19.99,
        "status": "confirmed",
    }

    status, verify_body, _ = _http_json(
        "POST",
        f"{base_url}/_local/verify",
        {
            "sale_id": SALE_ID,
            "sku": SKU,
            "expected_order_ids": [order_id],
            "expected_order_count": 1,
        },
    )
    assert status == 200
    assert verify_body["ok"] is True, verify_body
    assert verify_body["unfinished_queued_orders"] == []


def test_post_is_async_and_verify_reports_unfinished_queued_orders(stalled_harness):
    base_url = stalled_harness.base_url
    harness = stalled_harness.harness
    _seed(base_url, stock=2)

    status, body = _post_order(
        base_url, customer_id="customer-async", idempotency_key="async-key"
    )
    assert status == 202, body
    assert body["status"] == "queued"
    order_id = body["order_id"]

    status, status_body = _get_order_status(
        base_url, order_id, customer_id="customer-async"
    )
    assert status == 200
    assert status_body["order_id"] == order_id
    assert status_body["status"] == "queued"

    orders_table, inventory_table, _, outbox_table = _dynamodb_tables(harness)
    order_item = orders_table.get_item(Key={"order_id": order_id}, ConsistentRead=True)["Item"]
    assert order_item["status"] == "queued"
    inventory_item = inventory_table.get_item(
        Key={"sale_id": SALE_ID, "sku": SKU}, ConsistentRead=True
    )["Item"]
    assert int(inventory_item["available"]) == 2
    assert int(inventory_item["reserved"]) == 0
    pending_outbox = outbox_table.scan().get("Items", [])
    assert len(pending_outbox) == 1
    assert pending_outbox[0]["status"] == "PENDING"
    assert harness.pipeline_stats()["sqs_batches"] == 0
    assert harness.pipeline_stats()["stream_events_processed"] == 0

    status, verify_body, _ = _http_json(
        "POST",
        f"{base_url}/_local/verify",
        {
            "sale_id": SALE_ID,
            "sku": SKU,
            "expected_order_ids": [order_id],
            "expected_order_count": 1,
        },
    )
    assert status == 200
    assert verify_body["ok"] is False
    assert verify_body["checks"]["all_orders_terminal"] is False
    assert verify_body["checks"]["no_unfinished_queued_orders"] is False
    assert verify_body["checks"]["expected_orders_terminal"] is False
    assert verify_body["unfinished_queued_orders"] == [order_id]
    assert verify_body["summary"]["orders_queued"] == 1
    assert verify_body["expected_order_statuses"] == {order_id: "queued"}
    assert any("queued" in message for message in verify_body["errors"])


def test_unique_orders_duplicate_replay_and_idempotency_conflict(running_harness):
    base_url = running_harness.base_url
    harness = running_harness.harness
    _seed(base_url, stock=5)

    status_a, body_a = _post_order(
        base_url, customer_id="customer-a", idempotency_key="idem-a"
    )
    status_b, body_b = _post_order(
        base_url, customer_id="customer-b", idempotency_key="idem-b"
    )
    assert status_a == 202 and status_b == 202
    order_a = body_a["order_id"]
    order_b = body_b["order_id"]
    assert order_a != order_b
    assert _wait_for_terminal(base_url, order_a, customer_id="customer-a")[
        "status"
    ] == "confirmed"
    assert _wait_for_terminal(base_url, order_b, customer_id="customer-b")[
        "status"
    ] == "confirmed"

    status, owner_body, _ = _http_json(
        "GET", f"{base_url}/orders/{order_a}", headers=_bearer("customer-a")
    )
    assert status == 200, owner_body
    assert owner_body["order_id"] == order_a
    status, non_owner_body, _ = _http_json(
        "GET", f"{base_url}/orders/{order_a}", headers=_bearer("customer-b")
    )
    assert status == 404 and non_owner_body == {"error": "order_not_found"}

    replay_payload = {
        "items": [{"sku": SKU, "quantity": 1}],
    }
    status, replay_body = _post_order(
        base_url,
        customer_id="customer-a",
        idempotency_key="idem-a",
        payload_override=replay_payload,
    )
    assert status == 200, replay_body
    assert replay_body["order_id"] == order_a
    assert replay_body["duplicate"] is True
    assert replay_body["status"] == "confirmed"

    conflict_payload = {
        "items": [{"sku": SKU, "quantity": 2}],
    }
    status, conflict_body = _post_order(
        base_url,
        customer_id="customer-a",
        idempotency_key="idem-a",
        payload_override=conflict_payload,
    )
    assert status == 409
    assert conflict_body["error"] == "idempotency_conflict"

    orders_table, inventory_table, _, outbox_table = _dynamodb_tables(harness)
    order_ids = {item["order_id"] for item in orders_table.scan().get("Items", [])}
    assert order_ids == {order_a, order_b}
    outbox_items = outbox_table.scan().get("Items", [])
    assert len(outbox_items) == 2
    assert {item["order_id"] for item in outbox_items} == {order_a, order_b}
    inventory_item = inventory_table.get_item(
        Key={"sale_id": SALE_ID, "sku": SKU}, ConsistentRead=True
    )["Item"]
    assert int(inventory_item["available"]) == 3
    assert int(inventory_item["reserved"]) == 2

    status, verify_body, _ = _http_json(
        "POST",
        f"{base_url}/_local/verify",
        {
            "sale_id": SALE_ID,
            "sku": SKU,
            "expected_order_ids": [order_a, order_b],
            "expected_order_count": 2,
        },
    )
    assert status == 200
    assert verify_body["ok"] is True, verify_body
    assert verify_body["summary"]["orders_total"] == 2
    assert verify_body["summary"]["orders_confirmed"] == 2
    assert verify_body["duplicate_idempotency_entries"] == []


def test_concurrent_purchases_never_oversell(running_harness):
    base_url = running_harness.base_url
    harness = running_harness.harness
    initial_stock = 6
    attempts = 20
    _seed(base_url, stock=initial_stock)

    def _attempt(index: int) -> tuple[int, dict]:
        return _post_order(
            base_url,
            customer_id=f"customer-{index}",
            idempotency_key=f"concurrent-key-{index}",
        )

    with ThreadPoolExecutor(max_workers=10) as executor:
        responses = list(executor.map(_attempt, range(attempts)))
    assert all(status == 202 for status, _ in responses), responses
    order_ids = [body["order_id"] for _, body in responses]
    assert len(set(order_ids)) == attempts

    statuses = {}
    for index, order_id in enumerate(order_ids):
        statuses[order_id] = _wait_for_terminal(
            base_url,
            order_id,
            customer_id=f"customer-{index}",
            timeout=20.0,
        )["status"]

    confirmed = [oid for oid, status in statuses.items() if status == "confirmed"]
    rejected = [oid for oid, status in statuses.items() if status == "rejected_out_of_stock"]
    assert len(confirmed) == initial_stock
    assert len(rejected) == attempts - initial_stock
    assert set(statuses.values()) == {"confirmed", "rejected_out_of_stock"}

    _, inventory_table, idempotency_table, _ = _dynamodb_tables(harness)
    inventory_item = inventory_table.get_item(
        Key={"sale_id": SALE_ID, "sku": SKU}, ConsistentRead=True
    )["Item"]
    assert int(inventory_item["total_stock"]) == initial_stock
    assert int(inventory_item["available"]) == 0
    assert int(inventory_item["reserved"]) == initial_stock
    assert int(inventory_item["available"]) >= 0
    assert int(inventory_item["reserved"]) >= 0
    idempotency_items = idempotency_table.scan().get("Items", [])
    assert len(idempotency_items) == attempts

    status, verify_body, _ = _http_json(
        "POST",
        f"{base_url}/_local/verify",
        {
            "sale_id": SALE_ID,
            "sku": SKU,
            "expected_order_ids": order_ids,
            "expected_order_count": attempts,
        },
    )
    assert status == 200
    assert verify_body["ok"] is True, verify_body
    assert verify_body["summary"]["orders_confirmed"] == initial_stock
    assert verify_body["summary"]["orders_rejected_out_of_stock"] == (
        attempts - initial_stock
    )
    assert verify_body["summary"]["confirmed_quantity_by_sku"] == {SKU: initial_stock}
    assert verify_body["summary"]["reserved_by_sku"] == {SKU: initial_stock}
    assert verify_body["summary"]["orders_queued"] == 0
    assert verify_body["summary"]["unfinished_queued_orders"] == 0
    assert all(verify_body["checks"].values()), verify_body
    assert verify_body["unfinished_orders"] == []
    assert verify_body["unfinished_queued_orders"] == []
    assert verify_body["errors"] == []


def test_priority_backend_lock_is_reentrant_and_favors_pipeline(local_api_server):
    lock = local_api_server._PriorityRLock()
    order: list[str] = []

    with lock:
        with lock:  # reentrant acquisition must not deadlock
            pass

        def _worker(label: str) -> None:
            with lock:
                order.append(label)

        normal_one = threading.Thread(
            target=_worker, args=("normal-1",), name="normal-1", daemon=True
        )
        normal_two = threading.Thread(
            target=_worker, args=("normal-2",), name="normal-2", daemon=True
        )
        pipeline = threading.Thread(
            target=_worker,
            args=("pipeline",),
            name=local_api_server.PIPELINE_THREAD_NAME,
            daemon=True,
        )

        normal_one.start()
        normal_two.start()
        _wait_until(
            lambda: len(lock._normal_waiters) == 2,
            timeout=2.0,
            interval=0.005,
        )
        pipeline.start()
        _wait_until(
            lambda: len(lock._priority_waiters) == 1,
            timeout=2.0,
            interval=0.005,
        )

    # Releasing hands the lock to the waiting pipeline thread before the two
    # normal waiters, then normal waiters proceed in FIFO order.
    for thread in (pipeline, normal_one, normal_two):
        thread.join(timeout=5.0)
        assert not thread.is_alive()
    assert order == ["pipeline", "normal-1", "normal-2"]

    with lock:
        order.append("main")
    assert order[-1] == "main"

    errors: list[BaseException] = []

    def _bad_release() -> None:
        try:
            lock.__exit__(None, None, None)
        except BaseException as exc:  # pragma: no cover - assertion captures it
            errors.append(exc)

    releaser = threading.Thread(target=_bad_release, daemon=True)
    releaser.start()
    releaser.join(timeout=5.0)
    assert len(errors) == 1 and isinstance(errors[0], RuntimeError)


def test_priority_backend_lock_recovers_from_interrupted_waiters(local_api_server):
    errors: list[BaseException] = []

    class _InterruptedQueuedEvent:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self.interrupt = threading.Event()

        def wait(self) -> None:
            self.entered.set()
            self.interrupt.wait(5.0)
            raise KeyboardInterrupt("interrupted before handoff")

        def set(self) -> None:
            raise AssertionError("queued waiter should not be handed the lock")

    queued_event = _InterruptedQueuedEvent()
    lock = local_api_server._PriorityRLock()
    lock._event_factory = lambda: queued_event

    def _interrupted_waiter() -> None:
        try:
            with lock:
                errors.append(AssertionError("must not acquire after interruption"))
        except KeyboardInterrupt:
            pass

    with lock:
        waiter = threading.Thread(
            target=_interrupted_waiter, name="interrupted-waiter", daemon=True
        )
        waiter.start()
        assert queued_event.entered.wait(2.0)
        assert len(lock._normal_waiters) == 1
        queued_event.interrupt.set()
        _wait_until(lambda: len(lock._normal_waiters) == 0, interval=0.005)
    waiter.join(timeout=5.0)
    assert not waiter.is_alive()
    assert errors == []
    assert lock._owner is None
    assert not lock._priority_waiters
    assert not lock._normal_waiters

    class _InterruptedAfterHandoffEvent:
        def __init__(self) -> None:
            self._wake = threading.Event()

        def wait(self) -> None:
            self._wake.wait(5.0)
            raise KeyboardInterrupt("interrupted after handoff")

        def set(self) -> None:
            self._wake.set()

    handoff_lock = local_api_server._PriorityRLock()
    events = [_InterruptedAfterHandoffEvent(), threading.Event()]
    handoff_lock._event_factory = lambda: events.pop(0)
    acquired: list[str] = []
    handoff_interrupted: list[bool] = []

    def _handoff_waiter() -> None:
        try:
            with handoff_lock:
                acquired.append("interrupted")
        except KeyboardInterrupt:
            handoff_interrupted.append(True)

    def _next_waiter() -> None:
        with handoff_lock:
            acquired.append("next")

    with handoff_lock:
        first = threading.Thread(
            target=_handoff_waiter, name="handoff-waiter", daemon=True
        )
        first.start()
        _wait_until(lambda: len(handoff_lock._normal_waiters) == 1, interval=0.005)
        second = threading.Thread(
            target=_next_waiter, name="next-waiter", daemon=True
        )
        second.start()
        _wait_until(lambda: len(handoff_lock._normal_waiters) == 2, interval=0.005)
    first.join(timeout=5.0)
    second.join(timeout=5.0)
    assert not first.is_alive()
    assert not second.is_alive()
    assert handoff_interrupted == [True]
    assert acquired == ["next"]
    assert handoff_lock._owner is None


def test_harness_stop_refuses_teardown_while_worker_alive(
    local_api_server, monkeypatch
):
    monkeypatch.setattr(local_api_server, "_WORKER_STOP_TIMEOUT_SECONDS", 0.05)
    harness = local_api_server.LocalHarness(enable_worker=False, poll_interval=0.005)
    harness.start()
    release = threading.Event()
    stuck = threading.Thread(
        target=release.wait, args=(5.0,), name="stuck-worker", daemon=True
    )
    stuck.start()
    harness._worker_thread = stuck
    try:
        with pytest.raises(RuntimeError, match="did not stop"):
            harness.stop()
        assert harness.is_started is True
        assert harness.is_running is False
        assert harness._mock is not None
        assert harness.pipeline_stats()["pending_stream_events"] == 0
    finally:
        release.set()
        stuck.join(timeout=5.0)
        harness.stop()
    assert harness.is_started is False
    assert harness._mock is None


def test_harness_restart_resets_pipeline_stats(local_api_server):
    harness = local_api_server.LocalHarness(enable_worker=False, poll_interval=0.005)
    harness.start()
    try:
        harness._increment_stat("stream_events_emitted", 3)
        harness._increment_stat("sqs_messages_failed", 1)
        harness._record_pipeline_error("first run")
        assert harness.pipeline_stats()["stream_events_emitted"] == 3
        assert harness.pipeline_stats()["pipeline_errors"]
        harness.stop()
        harness.start()
        stats = harness.pipeline_stats()
        assert stats["stream_events_emitted"] == 0
        assert stats["stream_events_processed"] == 0
        assert stats["outbox_batches"] == 0
        assert stats["notify_batches"] == 0
        assert stats["sqs_batches"] == 0
        assert stats["sqs_messages_received"] == 0
        assert stats["sqs_messages_deleted"] == 0
        assert stats["sqs_messages_failed"] == 0
        assert stats["pipeline_errors"] == []
        assert stats["pending_stream_events"] == 0
    finally:
        harness.stop()


def test_http_server_bounds_concurrent_handler_execution(
    local_api_server, monkeypatch
):
    monkeypatch.setattr(local_api_server, "_HTTP_REQUEST_WORKERS", 2)
    harness = local_api_server.LocalHarness(poll_interval=0.005)
    harness.start()
    state_lock = threading.Lock()
    active = 0
    max_active = 0
    original_seed = harness.seed_inventory

    def _slow_seed(payload: dict) -> dict:
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.2)
            return original_seed(payload)
        finally:
            with state_lock:
                active -= 1

    harness.seed_inventory = _slow_seed  # type: ignore[method-assign]
    server = local_api_server.create_http_server(harness, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        def _seed(index: int) -> int:
            status, _, _ = _http_json(
                "POST",
                f"{server.base_url}/_local/inventory",
                {
                    "sale_id": f"sale-worker-limit-{index}",
                    "items": [{"sku": SKU, "stock": 1, "unit_price": PRICE}],
                },
            )
            return status

        with ThreadPoolExecutor(max_workers=6) as executor:
            statuses = list(executor.map(_seed, range(6)))
        assert statuses == [201] * 6
        assert max_active == 2
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        harness.stop()


def test_repeated_transactions_do_not_retain_moto_table_snapshots(running_harness):
    import gc

    from moto.dynamodb.models.table import Table

    base_url = running_harness.base_url
    harness = running_harness.harness
    sale_id = "sale-bounded-moto"
    attempts = 20
    _seed(base_url, sale_id=sale_id, stock=attempts)

    for index in range(attempts):
        status, body = _post_order(
            base_url,
            sale_id=sale_id,
            customer_id=f"bounded-customer-{index}",
            idempotency_key=f"bounded-key-{index}",
        )
        assert status == 202, body

    deadline = time.monotonic() + 20.0
    while True:
        status, body, _ = _http_json(
            "POST",
            f"{base_url}/_local/verify",
            {"sale_id": sale_id, "expected_order_count": attempts},
        )
        summary = body.get("summary", {})
        if (
            status == 200
            and body.get("ok") is True
            and summary.get("orders_terminal") == attempts
            and harness.pipeline_stats()["pending_stream_events"] == 0
        ):
            break
        if time.monotonic() >= deadline:
            raise AssertionError(f"orders did not drain in time: {body}")
        time.sleep(0.02)

    gc.collect()
    live_tables = [obj for obj in gc.get_objects() if isinstance(obj, Table)]
    assert len(live_tables) == 4
    stream_shards = [
        table.stream_shard for table in live_tables if table.stream_shard is not None
    ]
    assert len(stream_shards) == 2
    assert all(len(shard.items) == 0 for shard in stream_shards)
    assert Table.instances_tracked == []


def test_verify_inventory_detects_corruption_and_unfinished_orders(stalled_harness):
    base_url = stalled_harness.base_url
    harness = stalled_harness.harness
    _seed(base_url, stock=2)

    first_status, first_body = _post_order(
        base_url, customer_id="customer-1", idempotency_key="verify-key-1"
    )
    second_status, second_body = _post_order(
        base_url, customer_id="customer-2", idempotency_key="verify-key-2"
    )
    assert first_status == 202 and second_status == 202
    first_order = first_body["order_id"]
    second_order = second_body["order_id"]

    orders_table, inventory_table, idempotency_table, _ = _dynamodb_tables(harness)
    inventory_key = {"sale_id": SALE_ID, "sku": SKU}
    key_by_order = {
        item["order_id"]: item["idempotency_key"]
        for item in idempotency_table.scan().get("Items", [])
    }
    first_idempotency_key = key_by_order[first_order]
    second_idempotency_key = key_by_order[second_order]
    assert first_idempotency_key != second_idempotency_key
    assert first_idempotency_key.startswith("v1:")
    assert second_idempotency_key.startswith("v1:")

    def _verify(**overrides) -> dict:
        kwargs = {
            "sku": SKU,
            "expected_order_ids": [first_order, second_order],
            "expected_order_count": 2,
        }
        kwargs.update(overrides)
        return harness.verify_inventory(SALE_ID, **kwargs)

    queued = _verify()
    assert queued["ok"] is False
    assert queued["checks"]["all_orders_terminal"] is False
    assert queued["checks"]["no_unfinished_queued_orders"] is False
    assert queued["checks"]["expected_orders_terminal"] is False
    assert queued["checks"]["expected_order_count_matches"] is True
    assert queued["checks"]["inventory_non_negative"] is True
    assert queued["checks"]["available_plus_reserved_equals_total"] is True
    assert queued["checks"]["confirmed_quantities_match_reserved"] is True
    assert queued["checks"]["no_double_reservation"] is True
    assert queued["checks"]["no_duplicate_idempotency_orders"] is True
    assert queued["checks"]["idempotency_records_consistent"] is True
    assert queued["checks"]["sku_present"] is True
    assert queued["unfinished_queued_orders"] == sorted([first_order, second_order])
    assert queued["summary"]["orders_queued"] == 2

    orders_table.update_item(
        Key={"order_id": first_order},
        UpdateExpression="SET #status = :status",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": "confirmed"},
    )
    inventory_table.update_item(
        Key=inventory_key,
        UpdateExpression="SET available = :available, reserved = :reserved",
        ExpressionAttributeValues={":available": 1, ":reserved": 1},
    )
    partially_done = _verify()
    assert partially_done["ok"] is False
    assert partially_done["checks"]["all_orders_terminal"] is False
    assert partially_done["checks"]["no_unfinished_queued_orders"] is False
    assert partially_done["checks"]["expected_orders_terminal"] is False
    assert partially_done["checks"]["confirmed_quantities_match_reserved"] is True
    assert partially_done["unfinished_queued_orders"] == [second_order]
    assert partially_done["expected_order_statuses"] == {
        first_order: "confirmed",
        second_order: "queued",
    }

    orders_table.update_item(
        Key={"order_id": second_order},
        UpdateExpression="SET #status = :status",
        ExpressionAttributeNames={"#status": "status"},
        ExpressionAttributeValues={":status": "rejected_out_of_stock"},
    )
    done = _verify()
    assert done["ok"] is True, done
    assert done["errors"] == []
    assert done["summary"]["orders_total"] == 2
    assert done["summary"]["orders_terminal"] == 2
    assert done["summary"]["orders_confirmed"] == 1
    assert done["summary"]["orders_rejected_out_of_stock"] == 1
    assert done["summary"]["orders_queued"] == 0
    assert done["unfinished_orders"] == []
    assert done["unfinished_queued_orders"] == []

    inventory_table.update_item(
        Key=inventory_key,
        UpdateExpression="SET available = :available",
        ExpressionAttributeValues={":available": -1},
    )
    negative = _verify()
    assert negative["ok"] is False
    assert negative["checks"]["inventory_non_negative"] is False
    assert negative["checks"]["available_plus_reserved_equals_total"] is False
    assert any("negative" in message for message in negative["errors"])
    inventory_table.update_item(
        Key=inventory_key,
        UpdateExpression="SET available = :available",
        ExpressionAttributeValues={":available": 1},
    )

    inventory_table.update_item(
        Key=inventory_key,
        UpdateExpression="SET reserved = :reserved",
        ExpressionAttributeValues={":reserved": 2},
    )
    mismatched = _verify()
    assert mismatched["ok"] is False
    assert mismatched["checks"]["available_plus_reserved_equals_total"] is False
    assert mismatched["checks"]["confirmed_quantities_match_reserved"] is False
    assert mismatched["checks"]["no_double_reservation"] is False
    inventory_table.update_item(
        Key=inventory_key,
        UpdateExpression="SET reserved = :reserved",
        ExpressionAttributeValues={":reserved": 1},
    )

    orders_table.put_item(
        Item={
            "order_id": "duplicate-key-order",
            "sale_id": SALE_ID,
            "customer_id": "customer-dup",
            "owner_subject": "customer-dup",
            "idempotency_key": first_idempotency_key,
            "status": "rejected_out_of_stock",
            "failure_reason": "out_of_stock",
            "items": [],
        }
    )
    duplicated = _verify(expected_order_count=3)
    assert duplicated["ok"] is False
    assert duplicated["checks"]["no_duplicate_idempotency_orders"] is False
    assert duplicated["checks"]["idempotency_records_consistent"] is False
    assert duplicated["duplicate_idempotency_entries"] == [
        {
            "idempotency_key": first_idempotency_key,
            "order_ids": sorted([first_order, "duplicate-key-order"]),
        }
    ]
    orders_table.delete_item(Key={"order_id": "duplicate-key-order"})

    idempotency_table.update_item(
        Key={"sale_id": SALE_ID, "idempotency_key": second_idempotency_key},
        UpdateExpression="SET order_id = :order_id",
        ExpressionAttributeValues={":order_id": "ghost-order"},
    )
    bad_record = _verify()
    assert bad_record["ok"] is False
    assert bad_record["checks"]["idempotency_records_consistent"] is False
    assert any("ghost-order" in message for message in bad_record["errors"])
    idempotency_table.update_item(
        Key={"sale_id": SALE_ID, "idempotency_key": second_idempotency_key},
        UpdateExpression="SET order_id = :order_id",
        ExpressionAttributeValues={":order_id": second_order},
    )

    missing_expected = _verify(expected_order_ids=[first_order, "missing-order"])
    assert missing_expected["ok"] is False
    assert missing_expected["checks"]["expected_orders_terminal"] is False
    assert missing_expected["missing_expected_orders"] == ["missing-order"]
    assert missing_expected["expected_order_statuses"]["missing-order"] is None

    wrong_count = _verify(expected_order_count=5)
    assert wrong_count["ok"] is False
    assert wrong_count["checks"]["expected_order_count_matches"] is False
    assert any("expected 5 order(s), found 2" in msg for msg in wrong_count["errors"])

    wrong_sku = _verify(sku="OTHER-SKU")
    assert wrong_sku["ok"] is False
    assert wrong_sku["checks"]["sku_present"] is False

    missing_inventory = harness.verify_inventory("sale-does-not-exist")
    assert missing_inventory["ok"] is False
    assert missing_inventory["error"] == "inventory_not_found"


def test_custom_table_names_emit_stream_events_and_process_orders(local_api_server):
    custom_names = {
        "orders": "custom-orders-table",
        "inventory": "custom-inventory-table",
        "idempotency": "custom-idempotency-table",
        "outbox": "custom-outbox-table",
    }
    harness = local_api_server.LocalHarness(
        table_names=custom_names,
        poll_interval=0.005,
    )
    assert harness.orders_table_name == "custom-orders-table"
    harness.start()
    server = local_api_server.create_http_server(harness, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        base_url = server.base_url
        sale_id = "sale-custom-tables"
        _seed(base_url, sale_id=sale_id, stock=1)
        status, body = _post_order(
            base_url,
            sale_id=sale_id,
            customer_id="customer-custom",
            idempotency_key="custom-key-1",
        )
        assert status == 202, body
        terminal = _wait_for_terminal(
            base_url, body["order_id"], customer_id="customer-custom"
        )
        assert terminal["status"] == "confirmed"

        verify = harness.verify_inventory(
            sale_id,
            sku=SKU,
            expected_order_ids=[body["order_id"]],
            expected_order_count=1,
        )
        assert verify["ok"] is True, verify
        _wait_until(
            lambda: (
                harness.pipeline_stats()["pending_stream_events"] == 0
                and harness.pipeline_stats()["stream_events_processed"] >= 3
            ),
            timeout=5.0,
        )
        stats = harness.pipeline_stats()
        assert stats["stream_events_emitted"] >= 3
        assert stats["stream_events_processed"] >= 3
        assert stats["outbox_batches"] >= 1
        assert stats["notify_batches"] >= 1
        assert stats["sqs_messages_deleted"] >= 1
        assert stats["pipeline_errors"] == []
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        harness.stop()


def test_sqs_failed_messages_retry_promptly_and_redrive_to_dlq(local_api_server):
    harness = local_api_server.LocalHarness(
        visibility_timeout_seconds=30,
        max_receive_count=2,
        poll_interval=0.005,
    )
    harness.start()
    server = local_api_server.create_http_server(harness, port=0)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.01},
        daemon=True,
    )
    thread.start()
    try:
        sqs = harness._sqs
        assert harness.orders_queue_url and harness.orders_dlq_url
        poison_body = json.dumps(
            {
                "order_id": "legacy-poison-order",
                "customer_id": "customer-poison",
                "items": [
                    {
                        "sku": "FAIL-SKU-FORCE-ERROR",
                        "quantity": 1,
                        "unit_price": 10.0,
                    }
                ],
                "total": 10.0,
            }
        )
        sqs.send_message(QueueUrl=harness.orders_queue_url, MessageBody=poison_body)

        def _dlq_messages() -> list[dict]:
            response = sqs.receive_message(
                QueueUrl=harness.orders_dlq_url,
                MaxNumberOfMessages=10,
                WaitTimeSeconds=0,
            )
            return response.get("Messages", [])

        received: list[dict] = []
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            received = _dlq_messages()
            if received:
                break
            time.sleep(0.05)
        assert received, "poison message was not redriven to the orders DLQ"
        assert received[0]["Body"] == poison_body

        stats = harness.pipeline_stats()
        assert stats["sqs_messages_failed"] >= 2
        assert stats["sqs_messages_deleted"] == 0
        assert stats["pipeline_errors"]
        main_queue = sqs.receive_message(
            QueueUrl=harness.orders_queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=0,
        )
        assert main_queue.get("Messages", []) == []
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        harness.stop()


def test_seed_and_verify_cli_scripts(running_harness, tmp_path, capsys):
    base_url = running_harness.base_url
    seed_script = _load_script("seed_inventory")
    verify_script = _load_script("verify_inventory")

    assert (
        seed_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--sku",
                "SKU-CLI",
                "--stock",
                "4",
                "--unit-price",
                "12.50",
                "--base-url",
                base_url,
            ]
        )
        == 0
    )
    assert "Seeded inventory for sale sale-cli" in capsys.readouterr().out

    status, body, _ = _http_json(
        "GET", f"{base_url}/sales/sale-cli/inventory", headers=_bearer("cli-customer")
    )
    assert status == 200
    assert body["items"][0]["available"] == 4
    assert body["items"][0]["unit_price"] == "12.50"

    assert (
        seed_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--sku",
                "SKU-CLI",
                "--stock",
                "999",
                "--unit-price",
                "1.00",
                "--base-url",
                base_url,
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "refusing to reset existing stock" in captured.err
    status, body, _ = _http_json(
        "GET", f"{base_url}/sales/sale-cli/inventory", headers=_bearer("cli-customer")
    )
    assert status == 200
    assert body["items"][0]["available"] == 4
    assert body["items"][0]["total_stock"] == 4
    assert body["items"][0]["unit_price"] == "12.50"

    assert (
        verify_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--sku",
                "SKU-CLI",
                "--expected-order-count",
                "0",
                "--base-url",
                base_url,
            ]
        )
        == 0
    )
    assert "Sale sale-cli: PASS" in capsys.readouterr().out

    assert (
        verify_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--expected-order-count",
                "2",
                "--base-url",
                base_url,
            ]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "expected_order_count_matches" in captured.out
    assert "Sale sale-cli: FAIL" in captured.out

    assert (
        verify_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--expected-order-id",
                "missing-id",
                "--base-url",
                base_url,
            ]
        )
        == 1
    )
    assert "expected_orders_terminal" in capsys.readouterr().out

    assert (
        verify_script.main(
            ["--sale-id", "no-such-sale", "--base-url", base_url]
        )
        == 1
    )
    captured = capsys.readouterr()
    assert "inventory: not found" in captured.out
    assert "no inventory found" in captured.err

    assert (
        seed_script.main(
            [
                "--sale-id",
                "x",
                "--sku",
                "y",
                "--stock",
                "1",
                "--unit-price",
                "1.00",
                "--base-url",
                "http://example.com",
            ]
        )
        == 2
    )
    assert "loopback" in capsys.readouterr().err
    assert (
        verify_script.main(["--sale-id", "x", "--base-url", "http://example.com"])
        == 2
    )
    assert "loopback" in capsys.readouterr().err

    for bad_url in (
        "https://127.0.0.1:8000",
        "http://[::1]:8000",
        "http://user:pass@127.0.0.1:8000",
        "http://127.0.0.1:8000/path",
        "http://127.0.0.1:8000?x=1",
        "http://127.0.0.1:notaport",
    ):
        with pytest.raises(seed_script.LocalHarnessClientError) as exc_info:
            seed_script.validate_local_base_url(bad_url)
        assert exc_info.value.exit_code == 2
    assert (
        seed_script.validate_local_base_url("http://localhost:8000/")
        == "http://localhost:8000"
    )

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
    closed_base_url = f"http://127.0.0.1:{unused_port}"
    assert (
        seed_script.main(
            [
                "--sale-id",
                "x",
                "--sku",
                "y",
                "--stock",
                "1",
                "--unit-price",
                "1.00",
                "--base-url",
                closed_base_url,
            ]
        )
        == 2
    )
    assert "Could not reach" in capsys.readouterr().err
    assert (
        verify_script.main(["--sale-id", "x", "--base-url", closed_base_url]) == 2
    )
    assert "Could not reach" in capsys.readouterr().err

    status, body = _post_order(
        base_url,
        sale_id="sale-cli",
        sku="SKU-CLI",
        customer_id="cli-customer",
        idempotency_key="cli-key",
    )
    assert status == 202, body
    order_id = body["order_id"]
    _wait_for_terminal(base_url, order_id, customer_id="cli-customer")

    orders_file = tmp_path / "orders.txt"
    orders_file.write_text(f"# expected orders\n{order_id}\n", encoding="utf-8")
    assert (
        verify_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--sku",
                "SKU-CLI",
                "--expected-orders-file",
                str(orders_file),
                "--expected-order-count",
                "1",
                "--base-url",
                base_url,
            ]
        )
        == 0
    )
    assert "Sale sale-cli: PASS" in capsys.readouterr().out

    status, body = _post_order(
        base_url,
        sale_id="sale-cli",
        sku="SKU-CLI",
        customer_id="cli-customer-2",
        idempotency_key="cli-key-2",
    )
    assert status == 202, body
    second_order_id = body["order_id"]
    assert (
        verify_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--sku",
                "SKU-CLI",
                "--expected-order-id",
                second_order_id,
                "--expected-order-count",
                "2",
                "--wait-seconds",
                "10",
                "--poll-interval",
                "0.05",
                "--base-url",
                base_url,
            ]
        )
        == 0
    )
    assert "Sale sale-cli: PASS" in capsys.readouterr().out

    assert (
        verify_script.main(
            [
                "--sale-id",
                "sale-cli",
                "--json",
                "--base-url",
                base_url,
            ]
        )
        == 0
    )
    json_output = capsys.readouterr().out
    parsed = json.loads(json_output)
    assert parsed["ok"] is True
    assert parsed["summary"]["orders_total"] == 2


def test_fault_injection_drops_committed_order_response_and_same_key_recovers(
    running_harness,
):
    base_url = running_harness.base_url
    _seed(base_url, stock=2)

    status, body, _ = _http_json(
        "POST",
        f"{base_url}/_local/faults",
        {"mode": "drop_order_response_after_commit", "count": 1},
    )
    assert status == 200, body
    assert body["drop_order_responses_remaining"] == 1
    assert body["drop_order_responses_injected"] == 0

    payload = {
        "items": [{"sku": SKU, "quantity": 1}],
    }
    with pytest.raises((ConnectionError, urllib.error.URLError)):
        _http_json(
            "POST",
            f"{base_url}/sales/{SALE_ID}/orders",
            payload,
            headers={
                "Idempotency-Key": "drop-key",
                **_bearer("cust-drop"),
            },
        )

    status, fault_state, _ = _http_json("GET", f"{base_url}/_local/faults")
    assert status == 200
    assert fault_state["drop_order_responses_remaining"] == 0
    assert fault_state["drop_order_responses_injected"] == 1

    status, recovery = _post_order(
        base_url,
        customer_id="cust-drop",
        idempotency_key="drop-key",
        payload_override=payload,
    )
    assert status == 200, recovery
    assert recovery["duplicate"] is True
    order_id = recovery["order_id"]
    assert recovery["status"] in TERMINAL_STATUSES | {"queued"}
    assert _wait_for_terminal(base_url, order_id, customer_id="cust-drop")[
        "status"
    ] == "confirmed"

    status, verify_body, _ = _http_json(
        "POST",
        f"{base_url}/_local/verify",
        {
            "sale_id": SALE_ID,
            "sku": SKU,
            "expected_order_ids": [order_id],
            "expected_order_count": 1,
        },
    )
    assert status == 200, verify_body
    assert verify_body["ok"] is True
    assert verify_body["summary"]["orders_total"] == 1
    assert verify_body["summary"]["orders_confirmed"] == 1
    assert verify_body["summary"]["idempotency_records"] == 1
    assert verify_body["summary"]["reserved_by_sku"][SKU] == 1
    assert verify_body["summary"]["available"] == 1

    orders_table, inventory_table, idempotency_table, outbox_table = _dynamodb_tables(
        running_harness.harness
    )
    assert len(_scan_all(orders_table)) == 1
    assert len(_scan_all(idempotency_table)) == 1
    assert len(_scan_all(outbox_table)) == 1
    inventory_item = inventory_table.get_item(
        Key={"sale_id": SALE_ID, "sku": SKU}, ConsistentRead=True
    )["Item"]
    assert int(inventory_item["available"]) == 1
    assert int(inventory_item["reserved"]) == 1
    assert int(inventory_item["total_stock"]) == 2

    status, body, _ = _http_json(
        "POST",
        f"{base_url}/_local/faults",
        {"mode": "drop_order_response_after_commit", "count": 1},
    )
    assert status == 200 and body["drop_order_responses_remaining"] == 1
    status, duplicate = _post_order(
        base_url,
        customer_id="cust-drop",
        idempotency_key="drop-key",
        payload_override=payload,
    )
    assert status == 200 and duplicate["duplicate"] is True
    assert duplicate["order_id"] == order_id
    status, fault_state, _ = _http_json("GET", f"{base_url}/_local/faults")
    assert fault_state["drop_order_responses_remaining"] == 1
    assert fault_state["drop_order_responses_injected"] == 1

    status, body, _ = _http_json(
        "POST",
        f"{base_url}/_local/faults",
        {"mode": "drop_order_response_after_commit", "count": 0},
    )
    assert status == 200 and body["drop_order_responses_remaining"] == 0

    status, second = _post_order(
        base_url,
        customer_id="cust-normal",
        idempotency_key="normal-key",
    )
    assert status == 202, second
    assert second["duplicate"] is False
    second_order_id = second["order_id"]
    assert _wait_for_terminal(
        base_url, second_order_id, customer_id="cust-normal"
    )["status"] == "confirmed"

    status, verify_body, _ = _http_json(
        "POST",
        f"{base_url}/_local/verify",
        {
            "sale_id": SALE_ID,
            "sku": SKU,
            "expected_order_ids": [order_id, second_order_id],
            "expected_order_count": 2,
        },
    )
    assert status == 200, verify_body
    assert verify_body["ok"] is True
    assert verify_body["summary"]["orders_total"] == 2
    assert verify_body["summary"]["orders_confirmed"] == 2
    assert verify_body["summary"]["reserved_by_sku"][SKU] == 2


def _scan_all(table) -> list[dict]:
    items: list[dict] = []
    scan_kwargs: dict = {}
    while True:
        response = table.scan(**scan_kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return items
        scan_kwargs["ExclusiveStartKey"] = last_key


def test_fault_injection_control_endpoint_validation(running_harness):
    base_url = running_harness.base_url

    status, body, _ = _http_json("GET", f"{base_url}/_local/faults")
    assert status == 200
    assert body["mode"] == "drop_order_response_after_commit"
    assert body["drop_order_responses_remaining"] == 0

    status, body, headers = _http_json("DELETE", f"{base_url}/_local/faults")
    assert status == 405 and body == {"error": "method_not_allowed"}
    assert headers.get("Allow") == "GET, POST"

    status, body, _ = _http_json("POST", f"{base_url}/_local/faults")
    assert status == 400 and body == {"errors": ["request body is required"]}

    for invalid_payload in (
        [],
        {"mode": "unsupported", "count": 1},
        {"mode": "drop_order_response_after_commit", "count": -1},
        {"mode": "drop_order_response_after_commit", "count": True},
        {"mode": "drop_order_response_after_commit", "count": "1"},
    ):
        status, body, _ = _http_json(
            "POST", f"{base_url}/_local/faults", invalid_payload
        )
        assert status == 400, (invalid_payload, body)
