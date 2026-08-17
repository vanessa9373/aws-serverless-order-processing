"""End-to-end pipeline tests against moto-mocked AWS resources.

Each stage is invoked exactly as AWS would invoke it — an API Gateway
proxy event for validate_order, an SQS batch event for process_order, a
DynamoDB Streams event for notify — assembled from what the previous
stage actually produced (messages actually sent to SQS, items actually
written to DynamoDB), not hand-typed fixtures that could drift from
reality.
"""
from __future__ import annotations

import json
import time

from boto3.dynamodb.types import TypeSerializer

from common.schema import FORCED_FAILURE_SKU
from handlers import notify, process_order, validate_order

VALID_ORDER = {
    "customer_id": "cust-1",
    "items": [{"sku": "SKU-1", "quantity": 2, "unit_price": 10.0}],
    "total": 20.0,
}


def _api_event(body: dict) -> dict:
    return {"headers": {}, "body": json.dumps(body)}


def _receive_all(sqs, queue_url: str) -> list[dict]:
    resp = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0)
    return resp.get("Messages", [])


def _sqs_event_from_messages(messages: list[dict]) -> dict:
    return {
        "Records": [
            {"messageId": m["MessageId"], "body": m["Body"], "receiptHandle": m["ReceiptHandle"]}
            for m in messages
        ]
    }


def _stream_event_for_item(item: dict) -> dict:
    serializer = TypeSerializer()
    new_image = {k: serializer.serialize(v) for k, v in item.items()}
    return {"Records": [{"eventName": "INSERT", "dynamodb": {"NewImage": new_image}}]}


def test_valid_order_end_to_end_including_notification(aws_pipeline):
    # 1. Valid order accepted by the validate handler.
    response = validate_order.lambda_handler(_api_event(VALID_ORDER), None)
    assert response["statusCode"] == 202
    order_id = json.loads(response["body"])["order_id"]

    # 2. Message actually landed on the real (mocked) SQS queue.
    messages = _receive_all(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert len(messages) == 1

    # 3. Process handler consumes it and writes to DynamoDB.
    result = process_order.lambda_handler(_sqs_event_from_messages(messages), None)
    assert result["batchItemFailures"] == []

    # In real AWS, Lambda's SQS event-source mapping deletes a message once
    # it's processed without being reported in batchItemFailures — that
    # deletion isn't code the Lambda runs itself, so this test (and
    # scripts/demo.py) has to do it explicitly against moto, which doesn't
    # simulate that polling infrastructure.
    aws_pipeline["sqs"].delete_message(
        QueueUrl=aws_pipeline["main_queue_url"], ReceiptHandle=messages[0]["ReceiptHandle"]
    )

    item = aws_pipeline["table"].get_item(Key={"order_id": order_id})["Item"]
    assert item["status"] == "confirmed"
    assert item["customer_id"] == "cust-1"

    # 4. DynamoDB Streams INSERT event (built from the real item) triggers
    #    the notify handler, which publishes to the real (mocked) SNS topic.
    notify_result = notify.lambda_handler(_stream_event_for_item(item), None)
    assert notify_result["notificationsPublished"] == 1

    # 5. The SNS->SQS subscription actually received the notification —
    #    this proves the message was published, not just that .publish()
    #    was called without raising.
    notifications = _receive_all(aws_pipeline["sqs"], aws_pipeline["verification_queue_url"])
    assert len(notifications) == 1
    sns_envelope = json.loads(notifications[0]["Body"])
    published_message = json.loads(sns_envelope["Message"])
    assert published_message["order_id"] == order_id
    assert published_message["status"] == "confirmed"


def test_invalid_order_rejected_and_never_enqueued(aws_pipeline):
    invalid = {"customer_id": "", "items": [], "total": -1}
    response = validate_order.lambda_handler(_api_event(invalid), None)

    assert response["statusCode"] == 400
    body = json.loads(response["body"])
    assert len(body["errors"]) >= 3

    messages = _receive_all(aws_pipeline["sqs"], aws_pipeline["main_queue_url"])
    assert messages == []


def test_duplicate_order_is_idempotent(aws_pipeline):
    order_id = "fixed-order-id-for-duplicate-test"
    message_body = {**VALID_ORDER, "order_id": order_id, "correlation_id": "corr-1"}
    sqs_event = {
        "Records": [
            {"messageId": "m1", "body": json.dumps(message_body), "receiptHandle": "rh1"},
            {"messageId": "m2", "body": json.dumps(message_body), "receiptHandle": "rh2"},
        ]
    }

    result = process_order.lambda_handler(sqs_event, None)

    # Neither record is reported as a failure: the duplicate is a
    # successful no-op, not a retryable error.
    assert result["batchItemFailures"] == []

    # DynamoDB has exactly one item, not two.
    scan = aws_pipeline["table"].scan()
    matching = [i for i in scan["Items"] if i["order_id"] == order_id]
    assert len(matching) == 1


def test_processing_failure_triggers_retry_then_dlq(aws_pipeline):
    sqs = aws_pipeline["sqs"]
    failing_order = {
        "order_id": "will-fail",
        "customer_id": "cust-2",
        "items": [{"sku": FORCED_FAILURE_SKU, "quantity": 1, "unit_price": 1.0}],
        "total": 1.0,
        "correlation_id": "corr-fail",
    }
    sqs.send_message(QueueUrl=aws_pipeline["main_queue_url"], MessageBody=json.dumps(failing_order))

    # The queue's RedrivePolicy (set in the aws_pipeline fixture) has
    # maxReceiveCount=2. Each receive-without-delete below mirrors what
    # happens in production when process_order returns this message in
    # batchItemFailures: Lambda's SQS event source mapping does NOT
    # delete it, so it becomes visible again after VisibilityTimeout (set
    # to 1s on this queue specifically so the test doesn't need to sleep
    # for the default 30s).
    for attempt in range(1, 3):
        messages = _receive_all(sqs, aws_pipeline["main_queue_url"])
        assert len(messages) == 1, f"expected message to still be receivable on attempt {attempt}"
        result = process_order.lambda_handler(_sqs_event_from_messages(messages), None)
        assert result["batchItemFailures"] == [{"itemIdentifier": messages[0]["MessageId"]}]
        # Deliberately not deleting — a failed record must not be deleted,
        # exactly like returning it in batchItemFailures in production.
        time.sleep(1.2)  # let VisibilityTimeout (1s) expire before the next receive

    # After maxReceiveCount (2) redelivery attempts, SQS's redrive policy
    # moves the message to the DLQ instead of returning it again.
    main_queue_messages = _receive_all(sqs, aws_pipeline["main_queue_url"])
    assert main_queue_messages == [], "message should have redriven to the DLQ, not stayed on the main queue"

    dlq_messages = _receive_all(sqs, aws_pipeline["dlq_url"])
    assert len(dlq_messages) == 1
    assert json.loads(dlq_messages[0]["Body"])["order_id"] == "will-fail"
