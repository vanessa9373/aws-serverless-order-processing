"""Notification filtering and failure-handling tests for DynamoDB Streams -> SNS.

Legacy-style INSERT events with ``status = confirmed`` publish, and Phase 5
flash orders publish on the MODIFY transition ``queued -> confirmed``.
Inserts for non-confirmed orders, unrelated MODIFY transitions, rejected
orders, already-confirmed updates, and REMOVE events must not publish.

Failures are reported as DynamoDB Streams partial-batch failures using the
record's DynamoDB ``SequenceNumber`` so earlier published records are
preserved and the failed record can retry.
"""
from __future__ import annotations

import json
from decimal import Decimal

import boto3
import pytest
from boto3.dynamodb.types import TypeSerializer

from handlers import notify


def _record(
    item: dict,
    event_name: str = "INSERT",
    old_item: dict | None = None,
    sequence: str = "seq-1",
    event_id: str | None = None,
) -> dict:
    serializer = TypeSerializer()
    new_image = {key: serializer.serialize(value) for key, value in item.items()}
    record = {
        "eventID": event_id or f"event-{sequence}",
        "eventName": event_name,
        "dynamodb": {"SequenceNumber": sequence, "NewImage": new_image},
    }
    if old_item is not None:
        record["dynamodb"]["OldImage"] = {
            key: serializer.serialize(value) for key, value in old_item.items()
        }
    return record


def _event(*records: dict) -> dict:
    return {"Records": list(records)}


def _order(status: str | None = "confirmed", order_id: str = "order-1") -> dict:
    item = {
        "order_id": order_id,
        "customer_id": "cust-1",
        "total": Decimal("20.00"),
        "correlation_id": "corr-1",
    }
    if status is not None:
        item["status"] = status
    return item


def _receive_notifications(aws_pipeline) -> list[dict]:
    response = aws_pipeline["sqs"].receive_message(
        QueueUrl=aws_pipeline["verification_queue_url"],
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    )
    return response.get("Messages", [])


def test_confirmed_insert_publishes_notification(aws_pipeline):
    result = notify.lambda_handler(
        _event(_record(_order("confirmed", "legacy-order-1"))), None
    )

    assert result == {"batchItemFailures": []}
    notifications = _receive_notifications(aws_pipeline)
    assert len(notifications) == 1
    envelope = json.loads(notifications[0]["Body"])
    message = json.loads(envelope["Message"])
    assert message == {
        "order_id": "legacy-order-1",
        "customer_id": "cust-1",
        "total": 20.0,
        "status": "confirmed",
    }


def test_queued_insert_does_not_publish_notification(aws_pipeline):
    result = notify.lambda_handler(
        _event(_record(_order("queued", "flash-order-1"))), None
    )

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_rejected_out_of_stock_insert_does_not_publish_notification(aws_pipeline):
    result = notify.lambda_handler(
        _event(_record(_order("rejected_out_of_stock", "flash-order-2"))), None
    )

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


@pytest.mark.parametrize(
    "status",
    ["pending", "processing", "cancelled", "CONFIRMED", "", None],
)
def test_other_non_confirmed_inserts_do_not_publish_notification(aws_pipeline, status):
    result = notify.lambda_handler(_event(_record(_order(status, "other-order"))), None)

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_batch_publishes_only_confirmed_inserts(aws_pipeline):
    event = _event(
        _record(_order("queued", "queued-order"), sequence="seq-queued"),
        _record(_order("confirmed", "confirmed-order"), sequence="seq-confirmed"),
        _record(_order("rejected_out_of_stock", "rejected-order"), sequence="seq-rejected"),
    )

    result = notify.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    notifications = _receive_notifications(aws_pipeline)
    assert len(notifications) == 1
    message = json.loads(json.loads(notifications[0]["Body"])["Message"])
    assert message["order_id"] == "confirmed-order"
    assert message["status"] == "confirmed"


def test_modify_event_is_ignored_even_when_status_is_confirmed(aws_pipeline):
    result = notify.lambda_handler(
        _event(_record(_order("confirmed", "modified-order"), "MODIFY")), None
    )

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_modify_queued_to_confirmed_publishes_confirmation(aws_pipeline):
    old_item = _order("queued", "flash-order-1")
    new_item = _order("confirmed", "flash-order-1")

    result = notify.lambda_handler(
        _event(_record(new_item, "MODIFY", old_item, sequence="seq-modify")), None
    )

    assert result == {"batchItemFailures": []}
    notifications = _receive_notifications(aws_pipeline)
    assert len(notifications) == 1
    envelope = json.loads(notifications[0]["Body"])
    assert envelope["Subject"] == "Order confirmed: flash-order-1"
    message = json.loads(envelope["Message"])
    assert message == {
        "order_id": "flash-order-1",
        "customer_id": "cust-1",
        "total": 20.0,
        "status": "confirmed",
    }
    assert envelope["MessageAttributes"]["correlation_id"]["Value"] == "corr-1"


@pytest.mark.parametrize(
    ("old_status", "new_status"),
    [
        ("queued", "queued"),
        ("queued", "rejected_out_of_stock"),
        ("queued", "rejected_price_changed"),
        ("confirmed", "confirmed"),
        ("confirmed", "queued"),
        ("rejected_out_of_stock", "confirmed"),
        ("rejected_price_changed", "confirmed"),
        (None, "confirmed"),
    ],
)
def test_unrelated_modify_transitions_do_not_publish(aws_pipeline, old_status, new_status):
    old_item = _order(old_status, "flash-order-ignored")
    new_item = _order(new_status, "flash-order-ignored")

    result = notify.lambda_handler(
        _event(_record(new_item, "MODIFY", old_item)), None
    )

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_remove_event_is_ignored(aws_pipeline):
    result = notify.lambda_handler(
        _event(_record(_order("confirmed", "removed-order"), "REMOVE")), None
    )

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_batch_publishes_only_legacy_insert_and_queued_to_confirmed_modify(aws_pipeline):
    event = _event(
        _record(_order("confirmed", "legacy-confirmed"), sequence="seq-1"),
        _record(
            _order("confirmed", "flash-modify"),
            "MODIFY",
            _order("queued", "flash-modify"),
            sequence="seq-2",
        ),
        _record(
            _order("confirmed", "flash-already-confirmed"),
            "MODIFY",
            _order("confirmed", "flash-already-confirmed"),
            sequence="seq-3",
        ),
        _record(
            _order("rejected_out_of_stock", "flash-rejected"),
            "MODIFY",
            _order("queued", "flash-rejected"),
            sequence="seq-4",
        ),
        _record(_order("queued", "queued-insert"), sequence="seq-5"),
    )

    result = notify.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    notifications = _receive_notifications(aws_pipeline)
    assert len(notifications) == 2
    order_ids = {
        json.loads(json.loads(notification["Body"])["Message"])["order_id"]
        for notification in notifications
    }
    assert order_ids == {"legacy-confirmed", "flash-modify"}


def test_sns_publish_failure_stops_batch_and_reports_sequence_checkpoint(
    aws_pipeline, monkeypatch
):
    real_sns = boto3.client("sns", region_name="us-east-1")
    calls: list[str] = []
    failing_orders = {"order-2"}

    class _FlakySns:
        def publish(self, **kwargs):
            payload = json.loads(kwargs["Message"])
            calls.append(payload["order_id"])
            if payload["order_id"] in failing_orders:
                raise RuntimeError("SNS temporarily unavailable")
            return real_sns.publish(**kwargs)

    monkeypatch.setattr(notify, "_sns_client", lambda: _FlakySns())

    event = _event(
        _record(_order("confirmed", "order-1"), sequence="seq-1", event_id="event-1"),
        _record(_order("confirmed", "order-2"), sequence="seq-2", event_id="event-2"),
        _record(_order("confirmed", "order-3"), sequence="seq-3", event_id="event-3"),
    )

    result = notify.lambda_handler(event, None)

    # SequenceNumber (not eventID) is the checkpoint; processing stops before
    # order-3 and order-1's successful publication is preserved.
    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-2"}]}
    assert calls == ["order-1", "order-2"]
    notifications = _receive_notifications(aws_pipeline)
    assert len(notifications) == 1
    assert json.loads(json.loads(notifications[0]["Body"])["Message"])["order_id"] == "order-1"

    # Retrying from the failed checkpoint publishes order-2 and order-3 once;
    # order-1 is not republished because the retry starts at seq-2.
    failing_orders.clear()
    retry_event = _event(
        _record(_order("confirmed", "order-2"), sequence="seq-2", event_id="event-2"),
        _record(_order("confirmed", "order-3"), sequence="seq-3", event_id="event-3"),
    )
    retry_result = notify.lambda_handler(retry_event, None)

    assert retry_result == {"batchItemFailures": []}
    assert calls == ["order-1", "order-2", "order-2", "order-3"]
    retry_notifications = _receive_notifications(aws_pipeline)
    assert len(retry_notifications) == 2
    retry_order_ids = {
        json.loads(json.loads(notification["Body"])["Message"])["order_id"]
        for notification in retry_notifications
    }
    assert retry_order_ids == {"order-2", "order-3"}


def test_sns_publish_failure_on_queued_to_confirmed_modify_reports_sequence(
    aws_pipeline, monkeypatch
):
    class _FailingSns:
        def publish(self, **kwargs):
            raise RuntimeError("SNS unavailable")

    monkeypatch.setattr(notify, "_sns_client", lambda: _FailingSns())
    record = _record(
        _order("confirmed", "flash-fail"),
        "MODIFY",
        _order("queued", "flash-fail"),
        sequence="seq-modify-fail",
        event_id="event-modify-fail",
    )

    result = notify.lambda_handler(_event(record), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-modify-fail"}]}
    assert _receive_notifications(aws_pipeline) == []


@pytest.mark.parametrize(
    ("record", "expected_sequence"),
    [
        (
            {
                "eventName": "INSERT",
                "dynamodb": {"SequenceNumber": "seq-missing-image"},
            },
            "seq-missing-image",
        ),
        (
            {
                "eventName": "INSERT",
                "dynamodb": {
                    "SequenceNumber": "seq-bad-image",
                    "NewImage": "not-a-map",
                },
            },
            "seq-bad-image",
        ),
        (
            {
                "eventName": "INSERT",
                "dynamodb": {
                    "SequenceNumber": "seq-bad-type",
                    "NewImage": {"status": {"BOGUS": "value"}},
                },
            },
            "seq-bad-type",
        ),
        (
            {
                "eventName": "MODIFY",
                "dynamodb": {
                    "SequenceNumber": "seq-bad-old-image",
                    "NewImage": {"status": {"S": "confirmed"}},
                    "OldImage": {"status": {"BOGUS": "value"}},
                },
            },
            "seq-bad-old-image",
        ),
        (
            {
                "eventName": "MODIFY",
                "dynamodb": {
                    "SequenceNumber": "seq-bad-old-image-shape",
                    "NewImage": {"status": {"S": "confirmed"}},
                    "OldImage": "not-a-map",
                },
            },
            "seq-bad-old-image-shape",
        ),
    ],
)
def test_malformed_record_returns_batch_failure_with_sequence_number(
    aws_pipeline, record, expected_sequence
):
    result = notify.lambda_handler({"Records": [record]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": expected_sequence}]}
    assert _receive_notifications(aws_pipeline) == []


def test_irrelevant_record_with_unrelated_malformed_attribute_is_ignored(
    aws_pipeline,
):
    queued = _record(_order("queued", "queued-with-extra"), sequence="seq-queued-extra")
    queued["dynamodb"]["NewImage"]["unused"] = {"BOGUS": "value"}
    unrelated_modify = _record(
        _order("confirmed", "modify-with-extra"),
        "MODIFY",
        _order("confirmed", "modify-with-extra"),
        sequence="seq-modify-extra",
    )
    unrelated_modify["dynamodb"]["OldImage"]["unused"] = {"BOGUS": "value"}

    result = notify.lambda_handler(_event(queued, unrelated_modify), None)

    assert result == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_relevant_confirmed_record_with_malformed_attribute_returns_checkpoint(
    aws_pipeline,
):
    record = _record(_order("confirmed", "confirmed-with-bogus"), sequence="seq-bogus-extra")
    record["dynamodb"]["NewImage"]["unused"] = {"BOGUS": "value"}

    result = notify.lambda_handler(_event(record), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-bogus-extra"}]}
    assert _receive_notifications(aws_pipeline) == []


def test_malformed_first_record_stops_before_publishable_later_record(aws_pipeline):
    malformed = {
        "eventName": "INSERT",
        "eventID": "event-malformed",
        "dynamodb": {
            "SequenceNumber": "seq-malformed",
            "NewImage": {"status": {"BOGUS": "value"}},
        },
    }
    good = _record(_order("confirmed", "good-after-bad"), sequence="seq-good")

    result = notify.lambda_handler(_event(malformed, good), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-malformed"}]}
    assert _receive_notifications(aws_pipeline) == []


@pytest.mark.parametrize(
    "event",
    [
        None,
        {},
        {"Records": "not-a-list"},
        {"Records": ["not-a-record"]},
    ],
)
def test_invalid_stream_event_raises_without_silently_discarding(event):
    with pytest.raises(notify.NotificationError):
        notify.lambda_handler(event, None)


def test_failure_without_sequence_number_fails_invocation(aws_pipeline, monkeypatch):
    record = {
        "eventName": "INSERT",
        "dynamodb": {
            "NewImage": {
                "order_id": {"S": "missing-sequence"},
                "customer_id": {"S": "cust-1"},
                "status": {"S": "confirmed"},
                "correlation_id": {"S": "corr-1"},
                "total": {"N": "20.0"},
            }
        },
    }

    class _FailingSns:
        def publish(self, **kwargs):
            raise RuntimeError("SNS unavailable")

    monkeypatch.setattr(notify, "_sns_client", lambda: _FailingSns())

    # No SequenceNumber means no safe partial-batch checkpoint; fail loudly
    # rather than silently dropping the notification failure.
    with pytest.raises(RuntimeError, match="SNS unavailable"):
        notify.lambda_handler({"Records": [record]}, None)


def test_irrelevant_events_are_ignored_without_creating_sns_client(
    aws_pipeline, monkeypatch
):
    def fail_if_called():
        raise AssertionError("SNS client must not be created for irrelevant events")

    monkeypatch.setattr(notify, "_sns_client", fail_if_called)
    event = _event(
        _record(_order("queued", "still-queued"), sequence="seq-1"),
        _record(
            _order("rejected_out_of_stock", "rejected"),
            "MODIFY",
            _order("queued", "rejected"),
            sequence="seq-2",
        ),
        _record(
            _order("confirmed", "already-confirmed"),
            "MODIFY",
            _order("confirmed", "already-confirmed"),
            sequence="seq-3",
        ),
        _record(_order("confirmed", "removed"), "REMOVE", sequence="seq-4"),
    )

    assert notify.lambda_handler(event, None) == {"batchItemFailures": []}
    assert _receive_notifications(aws_pipeline) == []


def test_sns_client_initialization_failure_returns_sequence_checkpoint(
    aws_pipeline, monkeypatch
):
    monkeypatch.setattr(notify, "_sns_client", lambda: (_ for _ in ()).throw(
        RuntimeError("SNS client initialization failed")
    ))
    record = _record(_order("confirmed", "client-fail"), sequence="seq-client-fail")

    result = notify.lambda_handler(_event(record), None)

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-client-fail"}]}
    assert _receive_notifications(aws_pipeline) == []
