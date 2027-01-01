"""Integration and failure-handling tests for the transactional outbox publisher.

moto does not emulate real DynamoDB Streams polling/retry infrastructure, so
tests invoke the handler with synthetic stream records and explicitly control
SQS/DynamoDB failure injection.
"""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from handlers import outbox_publisher

REPLAY_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "replay_outbox.py"


def _load_replay_module():
    spec = importlib.util.spec_from_file_location("replay_outbox", REPLAY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def replay_outbox():
    return _load_replay_module()


def _payload(order_id: str = "order-1", *, unit_price: str = "19.90", total: str = "39.80"):
    return {
        "order_id": order_id,
        "sale_id": "sale-1",
        "customer_id": "C001",
        "items": [
            {
                "sku": "PHONE-001",
                "quantity": 2,
                "unit_price": unit_price,
                "line_total": total,
            }
        ],
        "total": total,
        "correlation_id": "corr-1",
        "request_hash": "a" * 64,
        "idempotency_key": "idem-1",
    }


def _payload_json(order_id: str = "order-1", **kwargs) -> str:
    return json.dumps(_payload(order_id, **kwargs), sort_keys=True, separators=(",", ":"))


def _put_outbox(
    table,
    outbox_id: str,
    *,
    status: str = "PENDING",
    payload: str | None = None,
    created_at: int | None = None,
    **extra,
):
    item = {
        "outbox_id": outbox_id,
        "order_id": f"order-{outbox_id}",
        "sale_id": "sale-1",
        "event_type": "ORDER_QUEUED",
        "payload": _payload_json(f"order-{outbox_id}") if payload is None else payload,
        "status": status,
        "created_at": int(time.time()) if created_at is None else created_at,
    }
    if status == "PUBLISHED":
        item["published_at"] = extra.pop("published_at", 1000)
    item.update(extra)
    table.put_item(Item=item)
    return item


def _stream_record(
    item: dict | None,
    *,
    event_name: str = "INSERT",
    sequence: str = "seq-1",
    event_id: str | None = None,
):
    serializer = TypeSerializer()
    record = {
        "eventID": event_id or f"event-{sequence}",
        "eventName": event_name,
        "dynamodb": {"SequenceNumber": sequence},
    }
    if item is not None:
        if event_name == "REMOVE":
            record["dynamodb"]["Keys"] = {
                "outbox_id": serializer.serialize(item["outbox_id"])
            }
            record["dynamodb"]["OldImage"] = {
                key: serializer.serialize(value) for key, value in item.items()
            }
        else:
            record["dynamodb"]["NewImage"] = {
                key: serializer.serialize(value) for key, value in item.items()
            }
    return record


def _messages(sqs, queue_url: str) -> list[dict]:
    response = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=10,
        WaitTimeSeconds=0,
    )
    return response.get("Messages", [])


def _consume_and_delete(sqs, queue_url: str) -> list[dict]:
    messages = _messages(sqs, queue_url)
    for message in messages:
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
    return messages


class _FailingSqs:
    def send_message(self, **kwargs):
        raise ClientError(
            {"Error": {"Code": "ServiceUnavailable", "Message": "SQS unavailable"}},
            "SendMessage",
        )


class _FailingUpdateTable:
    def __init__(self, table):
        self._table = table

    def get_item(self, **kwargs):
        return self._table.get_item(**kwargs)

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


class _ConditionalRaceTable:
    """Simulates another invocation updating the record before our condition."""

    def __init__(self, table, outbox_id: str, *, publish_winner: bool):
        self._table = table
        self._outbox_id = outbox_id
        self._publish_winner = publish_winner

    def get_item(self, **kwargs):
        return self._table.get_item(**kwargs)

    def update_item(self, **kwargs):
        if self._publish_winner:
            self._table.update_item(
                Key={"outbox_id": self._outbox_id},
                UpdateExpression=(
                    "SET #status = :published, published_at = :published_at"
                ),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":published": "PUBLISHED",
                    ":published_at": 424242,
                },
            )
        raise ClientError(
            {
                "Error": {
                    "Code": "ConditionalCheckFailedException",
                    "Message": "The conditional request failed",
                }
            },
            "UpdateItem",
        )


def test_outbox_lookup_uses_strongly_consistent_read():
    class CapturingTable:
        def __init__(self):
            self.kwargs = None

        def get_item(self, **kwargs):
            self.kwargs = kwargs
            return {"Item": {"outbox_id": "outbox-consistent", "status": "PENDING"}}

    table = CapturingTable()

    record = outbox_publisher.get_outbox_record("outbox-consistent", table=table)

    assert record["outbox_id"] == "outbox-consistent"
    assert table.kwargs == {
        "Key": {"outbox_id": "outbox-consistent"},
        "ConsistentRead": True,
    }


def test_publisher_sends_exact_payload_and_marks_published(aws_pipeline):
    table = aws_pipeline["outbox_table"]
    payload = _payload_json("order-1", unit_price="19.90", total="39.80")
    item = _put_outbox(table, "outbox-1", payload=payload)
    before = int(time.time())

    result = outbox_publisher.lambda_handler(
        {
            "Records": [
                _stream_record(item, sequence="seq-1", event_id="event-1")
            ]
        },
        None,
    )
    after = int(time.time())

    assert result == {"batchItemFailures": []}
    messages = _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert len(messages) == 1
    assert messages[0]["Body"] == payload
    assert '"unit_price":"19.90"' in messages[0]["Body"]
    assert '"total":"39.80"' in messages[0]["Body"]
    assert _messages(aws_pipeline["sqs"], aws_pipeline["verification_queue_url"]) == []

    stored = table.get_item(Key={"outbox_id": "outbox-1"})["Item"]
    assert stored["status"] == "PUBLISHED"
    assert before <= int(stored["published_at"]) <= after
    assert stored["published_at"] == stored["updated_at"]
    assert stored["payload"] == payload
    assert stored["created_at"] == item["created_at"]


def test_already_published_record_is_skipped(aws_pipeline):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(
        table,
        "outbox-already-published",
        status="PUBLISHED",
        published_at=1234,
    )

    result = outbox_publisher.lambda_handler(
        {"Records": [_stream_record(item, sequence="seq-published")]},
        None,
    )

    assert result == {"batchItemFailures": []}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []
    stored = table.get_item(Key={"outbox_id": "outbox-already-published"})["Item"]
    assert stored["status"] == "PUBLISHED"
    assert stored["published_at"] == 1234
    assert "updated_at" not in stored


def test_replayed_stream_insert_does_not_republish(aws_pipeline):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(table, "outbox-replay")
    event = {
        "Records": [_stream_record(item, sequence="seq-replay", event_id="event-replay")]
    }

    first = outbox_publisher.lambda_handler(event, None)
    assert first == {"batchItemFailures": []}
    first_messages = _consume_and_delete(
        aws_pipeline["sqs"], aws_pipeline["main_queue_url"]
    )
    assert [message["Body"] for message in first_messages] == [item["payload"]]

    second = outbox_publisher.lambda_handler(event, None)
    assert second == {"batchItemFailures": []}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []


@pytest.mark.parametrize("event_name", ["MODIFY", "REMOVE"])
def test_modify_and_remove_events_are_ignored(aws_pipeline, event_name):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(table, f"outbox-{event_name.lower()}")

    result = outbox_publisher.lambda_handler(
        {
            "Records": [
                _stream_record(item, event_name=event_name, sequence=f"seq-{event_name}")
            ]
        },
        None,
    )

    assert result == {"batchItemFailures": []}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []
    stored = table.get_item(Key={"outbox_id": item["outbox_id"]})["Item"]
    assert stored["status"] == "PENDING"
    assert "published_at" not in stored


def test_sqs_send_failure_returns_sequence_number_not_event_id(
    aws_pipeline, monkeypatch
):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(table, "outbox-sqs-fail")
    monkeypatch.setattr(outbox_publisher, "_sqs_client", lambda: _FailingSqs())

    result = outbox_publisher.lambda_handler(
        {
            "Records": [
                _stream_record(
                    item,
                    sequence="seq-sqs-fail",
                    event_id="event-id-must-not-be-used",
                )
            ]
        },
        None,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-sqs-fail"}]}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []
    stored = table.get_item(Key={"outbox_id": "outbox-sqs-fail"})["Item"]
    assert stored["status"] == "PENDING"
    assert "published_at" not in stored


def test_dynamodb_update_failure_after_sqs_send_can_duplicate_on_retry(
    aws_pipeline, monkeypatch
):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(table, "outbox-update-fail")
    event = {
        "Records": [
            _stream_record(item, sequence="seq-update-fail", event_id="event-update-fail")
        ]
    }
    monkeypatch.setattr(
        outbox_publisher, "_outbox_table", lambda: _FailingUpdateTable(table)
    )

    first = outbox_publisher.lambda_handler(event, None)
    assert first == {"batchItemFailures": [{"itemIdentifier": "seq-update-fail"}]}
    first_messages = _consume_and_delete(
        aws_pipeline["sqs"], aws_pipeline["main_queue_url"]
    )
    assert [message["Body"] for message in first_messages] == [item["payload"]]
    stored = table.get_item(Key={"outbox_id": "outbox-update-fail"})["Item"]
    assert stored["status"] == "PENDING"
    assert "published_at" not in stored

    # Retrying publishes the same payload again: documented at-least-once delivery.
    monkeypatch.setattr(outbox_publisher, "_outbox_table", lambda: table)
    retry = outbox_publisher.lambda_handler(event, None)
    assert retry == {"batchItemFailures": []}
    second_messages = _consume_and_delete(
        aws_pipeline["sqs"], aws_pipeline["main_queue_url"]
    )
    assert [message["Body"] for message in second_messages] == [item["payload"]]
    stored = table.get_item(Key={"outbox_id": "outbox-update-fail"})["Item"]
    assert stored["status"] == "PUBLISHED"
    assert "published_at" in stored


def test_conditional_check_failed_treats_concurrently_published_as_success(
    aws_pipeline, monkeypatch
):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(table, "outbox-race-won")
    racing_table = _ConditionalRaceTable(table, "outbox-race-won", publish_winner=True)
    monkeypatch.setattr(outbox_publisher, "_outbox_table", lambda: racing_table)

    result = outbox_publisher.lambda_handler(
        {"Records": [_stream_record(item, sequence="seq-race-won")]},
        None,
    )

    assert result == {"batchItemFailures": []}
    messages = _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert [message["Body"] for message in messages] == [item["payload"]]
    stored = table.get_item(Key={"outbox_id": "outbox-race-won"})["Item"]
    assert stored["status"] == "PUBLISHED"
    assert stored["published_at"] == 424242


def test_conditional_check_failed_with_non_published_state_fails_record(
    aws_pipeline, monkeypatch
):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(table, "outbox-race-lost")
    racing_table = _ConditionalRaceTable(table, "outbox-race-lost", publish_winner=False)
    monkeypatch.setattr(outbox_publisher, "_outbox_table", lambda: racing_table)

    result = outbox_publisher.lambda_handler(
        {"Records": [_stream_record(item, sequence="seq-race-lost")]},
        None,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-race-lost"}]}
    assert len(_messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])) == 1
    stored = table.get_item(Key={"outbox_id": "outbox-race-lost"})["Item"]
    assert stored["status"] == "PENDING"


@pytest.mark.parametrize(
    "event",
    [
        None,
        {},
        {"Records": "not-a-list"},
        {"Records": ["not-a-record"]},
        {"Records": [{"eventName": "INSERT"}]},
    ],
)
def test_invalid_stream_event_raises_without_silently_discarding(event):
    with pytest.raises(outbox_publisher.OutboxPublisherError):
        outbox_publisher.lambda_handler(event, None)


@pytest.mark.parametrize(
    ("record", "expected_sequence"),
    [
        (
            {"eventName": "INSERT", "dynamodb": {"SequenceNumber": "seq-missing-image"}},
            "seq-missing-image",
        ),
        (
            {
                "eventName": "INSERT",
                "dynamodb": {"SequenceNumber": "seq-empty-image", "NewImage": {}},
            },
            "seq-empty-image",
        ),
        (
            {
                "eventName": "INSERT",
                "dynamodb": {
                    "SequenceNumber": "seq-bad-type",
                    "NewImage": {"outbox_id": {"BOGUS": "value"}},
                },
            },
            "seq-bad-type",
        ),
        (
            {
                "eventName": "INSERT",
                "dynamodb": {
                    "SequenceNumber": "seq-blank-id",
                    "NewImage": {"outbox_id": {"S": ""}},
                },
            },
            "seq-blank-id",
        ),
        (
            {"eventName": "UNKNOWN", "dynamodb": {"SequenceNumber": "seq-unknown-event"}},
            "seq-unknown-event",
        ),
    ],
)
def test_malformed_records_return_batch_failure_with_sequence_number(
    aws_pipeline, record, expected_sequence
):
    result = outbox_publisher.lambda_handler({"Records": [record]}, None)

    assert result == {"batchItemFailures": [{"itemIdentifier": expected_sequence}]}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []


def test_missing_outbox_record_returns_batch_failure(aws_pipeline):
    missing_item = {"outbox_id": "outbox-does-not-exist"}
    result = outbox_publisher.lambda_handler(
        {
            "Records": [
                _stream_record(
                    missing_item,
                    sequence="seq-missing-record",
                    event_id="event-missing-record",
                )
            ]
        },
        None,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-missing-record"}]}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []
    assert (
        "Item"
        not in aws_pipeline["outbox_table"].get_item(
            Key={"outbox_id": "outbox-does-not-exist"}
        )
    )


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        ("PROCESSING", None),
        ("pending", None),
        ("PENDING", "{not-valid-json"),
        ("PENDING", "[1, 2, 3]"),
        ("PENDING", ""),
    ],
)
def test_unsupported_or_malformed_outbox_records_are_rejected(
    aws_pipeline, status, payload
):
    table = aws_pipeline["outbox_table"]
    item = _put_outbox(
        table,
        "outbox-invalid",
        status=status,
        payload=payload,
    )

    result = outbox_publisher.lambda_handler(
        {"Records": [_stream_record(item, sequence="seq-invalid")]},
        None,
    )

    assert result == {"batchItemFailures": [{"itemIdentifier": "seq-invalid"}]}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []
    stored = table.get_item(Key={"outbox_id": "outbox-invalid"})["Item"]
    assert stored["status"] == status
    assert "published_at" not in stored


def test_multiple_records_in_batch_are_all_published(aws_pipeline):
    table = aws_pipeline["outbox_table"]
    items = [
        _put_outbox(table, f"outbox-{index}", payload=_payload_json(f"order-{index}"))
        for index in range(3)
    ]
    event = {
        "Records": [
            _stream_record(item, sequence=f"seq-{index}", event_id=f"event-{index}")
            for index, item in enumerate(items)
        ]
    }

    result = outbox_publisher.lambda_handler(event, None)

    assert result == {"batchItemFailures": []}
    messages = _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert len(messages) == 3
    assert {message["Body"] for message in messages} == {
        item["payload"] for item in items
    }
    for item in items:
        stored = table.get_item(Key={"outbox_id": item["outbox_id"]})["Item"]
        assert stored["status"] == "PUBLISHED"
        assert "published_at" in stored


def test_partial_batch_failure_stops_at_first_failure_and_retry_skips_published(
    aws_pipeline,
):
    table = aws_pipeline["outbox_table"]
    item_a = _put_outbox(table, "outbox-a", payload=_payload_json("order-a"))
    item_b = _put_outbox(table, "outbox-b", payload=_payload_json("order-b"))
    item_c = _put_outbox(table, "outbox-c", payload="{broken-json")
    item_d = _put_outbox(table, "outbox-d", payload=_payload_json("order-d"))
    event = {
        "Records": [
            _stream_record(item_a, sequence="seq-1"),
            _stream_record(item_b, sequence="seq-2"),
            _stream_record(item_c, sequence="seq-3"),
            _stream_record(item_d, sequence="seq-4"),
        ]
    }

    first = outbox_publisher.lambda_handler(event, None)
    assert first == {"batchItemFailures": [{"itemIdentifier": "seq-3"}]}
    first_messages = _consume_and_delete(
        aws_pipeline["sqs"], aws_pipeline["main_queue_url"]
    )
    assert {message["Body"] for message in first_messages} == {
        item_a["payload"],
        item_b["payload"],
    }
    statuses = {
        item["outbox_id"]: table.get_item(Key={"outbox_id": item["outbox_id"]})["Item"][
            "status"
        ]
        for item in (item_a, item_b, item_c, item_d)
    }
    assert statuses == {
        "outbox-a": "PUBLISHED",
        "outbox-b": "PUBLISHED",
        "outbox-c": "PENDING",
        "outbox-d": "PENDING",
    }

    # Retry stops at the same failed record; already-published records are skipped.
    second = outbox_publisher.lambda_handler(event, None)
    assert second == {"batchItemFailures": [{"itemIdentifier": "seq-3"}]}
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []

    # Repairing the failed record allows retry to finish without republishing a/b.
    repaired_payload = _payload_json("order-c")
    table.update_item(
        Key={"outbox_id": "outbox-c"},
        UpdateExpression="SET payload = :payload",
        ExpressionAttributeValues={":payload": repaired_payload},
    )
    third = outbox_publisher.lambda_handler(event, None)
    assert third == {"batchItemFailures": []}
    third_messages = _consume_and_delete(
        aws_pipeline["sqs"], aws_pipeline["main_queue_url"]
    )
    assert {message["Body"] for message in third_messages} == {
        repaired_payload,
        item_d["payload"],
    }
    for item in (item_a, item_b, item_c, item_d):
        stored = table.get_item(Key={"outbox_id": item["outbox_id"]})["Item"]
        assert stored["status"] == "PUBLISHED"


def test_replay_outbox_dry_run_then_execute(aws_pipeline, replay_outbox):
    table = aws_pipeline["outbox_table"]
    now = int(time.time())
    old_item = _put_outbox(
        table,
        "outbox-old",
        payload=_payload_json("order-old"),
        created_at=now - 600,
    )
    new_item = _put_outbox(
        table,
        "outbox-new",
        payload=_payload_json("order-new"),
        created_at=now - 10,
    )
    published_item = _put_outbox(
        table,
        "outbox-published",
        status="PUBLISHED",
        payload=_payload_json("order-published"),
        created_at=now - 1000,
        published_at=777,
    )

    dry_lines: list[str] = []
    dry_result = replay_outbox.replay_pending_outbox(
        table,
        min_age_seconds=300,
        now=now,
        reporter=dry_lines.append,
    )

    assert dry_result["mode"] == "dry-run"
    assert dry_result["pending_seen"] == 2
    assert dry_result["eligible"] == 1
    assert dry_result["skipped_too_new"] == 1
    assert dry_result["would_publish"] == 1
    assert dry_result["published"] == 0
    dry_output = "\n".join(dry_lines)
    assert "outbox-old" in dry_output
    assert "C001" not in dry_output
    assert "PHONE-001" not in dry_output
    assert "correlation_id" not in dry_output
    assert _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"]) == []
    assert (
        table.get_item(Key={"outbox_id": "outbox-old"})["Item"]["status"]
        == "PENDING"
    )
    assert (
        table.get_item(Key={"outbox_id": "outbox-new"})["Item"]["status"]
        == "PENDING"
    )

    execute_lines: list[str] = []
    execute_result = replay_outbox.replay_pending_outbox(
        table,
        min_age_seconds=300,
        execute=True,
        now=now,
        sqs_client=aws_pipeline["sqs"],
        queue_url=aws_pipeline["main_queue_url"],
        reporter=execute_lines.append,
    )

    assert execute_result["mode"] == "execute"
    assert execute_result["published"] == 1
    assert execute_result["failed"] == 0
    execute_output = "\n".join(execute_lines)
    assert "C001" not in execute_output
    assert "PHONE-001" not in execute_output
    assert "correlation_id" not in execute_output
    messages = _messages(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert [message["Body"] for message in messages] == [old_item["payload"]]
    old_stored = table.get_item(Key={"outbox_id": "outbox-old"})["Item"]
    assert old_stored["status"] == "PUBLISHED"
    assert "published_at" in old_stored
    assert (
        table.get_item(Key={"outbox_id": "outbox-new"})["Item"]["status"]
        == "PENDING"
    )
    published_stored = table.get_item(Key={"outbox_id": "outbox-published"})[
        "Item"
    ]
    assert published_stored["published_at"] == 777
    assert new_item["status"] == "PENDING"
    assert published_item["status"] == "PUBLISHED"
