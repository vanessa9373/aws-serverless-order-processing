"""Runnable demonstration of every scenario this pipeline handles:
valid order, invalid order, duplicate order, processing failure, retry,
dead-letter-queue behavior, and the confirmation notification.

Runs against a moto-mocked AWS pipeline (no deployment, no cost, no
credentials needed) — the exact same handler code that would run in
Lambda, invoked the exact way AWS would invoke it at each stage.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import boto3
from boto3.dynamodb.types import TypeSerializer
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _banner(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


def _receive_all(sqs, queue_url):
    return sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=0).get(
        "Messages", []
    )


def _delete_succeeded(sqs, queue_url, messages, batch_item_failures):
    """In real AWS, Lambda's SQS event-source mapping deletes successfully
    processed messages automatically — that deletion is not code the
    Lambda function itself runs. moto only mocks direct API calls, it
    doesn't run that polling/deletion infrastructure, so this script has
    to do explicitly what AWS would otherwise do implicitly. Skipping
    this step is exactly what caused every message this demo ever
    processes successfully to also (eventually) show up in the DLQ."""
    failed_ids = {f["itemIdentifier"] for f in batch_item_failures}
    for m in messages:
        if m["MessageId"] not in failed_ids:
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])


def main() -> None:
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_REGION", "us-east-1")

    with mock_aws():
        from common.schema import FORCED_FAILURE_SKU
        from handlers import notify, process_order, validate_order

        sqs = boto3.client("sqs", region_name="us-east-1")
        dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
        sns = boto3.client("sns", region_name="us-east-1")

        dlq = sqs.create_queue(QueueName="orders-dlq")
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq["QueueUrl"], AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]
        main_queue = sqs.create_queue(
            QueueName="orders-queue",
            Attributes={
                "RedrivePolicy": json.dumps({"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "2"}),
                "VisibilityTimeout": "1",
            },
        )
        table = dynamodb.create_table(
            TableName="orders",
            KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "order_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
            StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"},
        )
        table.wait_until_exists()
        topic = sns.create_topic(Name="order-notifications")
        verify_queue = sqs.create_queue(QueueName="notification-verification-queue")
        verify_queue_arn = sqs.get_queue_attributes(
            QueueUrl=verify_queue["QueueUrl"], AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        sns.subscribe(TopicArn=topic["TopicArn"], Protocol="sqs", Endpoint=verify_queue_arn)

        os.environ["ORDER_QUEUE_URL"] = main_queue["QueueUrl"]
        os.environ["ORDERS_TABLE_NAME"] = "orders"
        os.environ["ORDER_NOTIFICATIONS_TOPIC_ARN"] = topic["TopicArn"]

        # ---- 1. Valid order ----
        _banner("1. VALID ORDER")
        valid_payload = {
            "customer_id": "cust-demo-1",
            "items": [{"sku": "SKU-1", "quantity": 2, "unit_price": 10.0}],
            "total": 20.0,
        }
        resp = validate_order.lambda_handler({"headers": {}, "body": json.dumps(valid_payload)}, None)
        print(f"validate_order -> {resp['statusCode']} {resp['body']}")
        order_id = json.loads(resp["body"])["order_id"]

        messages = _receive_all(sqs, main_queue["QueueUrl"])
        sqs_event = {
            "Records": [
                {"messageId": m["MessageId"], "body": m["Body"], "receiptHandle": m["ReceiptHandle"]}
                for m in messages
            ]
        }
        result = process_order.lambda_handler(sqs_event, None)
        print(f"process_order -> batchItemFailures={result['batchItemFailures']}")
        _delete_succeeded(sqs, main_queue["QueueUrl"], messages, result["batchItemFailures"])
        item = table.get_item(Key={"order_id": order_id})["Item"]
        print(f"DynamoDB item -> status={item['status']}, total={item['total']}")

        serializer = TypeSerializer()
        stream_event = {
            "Records": [
                {
                    "eventName": "INSERT",
                    "dynamodb": {"NewImage": {k: serializer.serialize(v) for k, v in item.items()}},
                }
            ]
        }
        notify_result = notify.lambda_handler(stream_event, None)
        print(f"notify -> batchItemFailures={notify_result['batchItemFailures']}")
        notifications = _receive_all(sqs, verify_queue["QueueUrl"])
        if notifications:
            body = json.loads(json.loads(notifications[0]["Body"])["Message"])
            # Do not print customer identity from the notification payload.
            print(
                "SNS notification received -> "
                f"order_id={body.get('order_id')!r}, "
                f"status={body.get('status')!r}, "
                f"total={body.get('total')!r}"
            )

        # ---- 2. Invalid order ----
        _banner("2. INVALID ORDER")
        invalid_payload = {"customer_id": "", "items": [], "total": -5}
        resp = validate_order.lambda_handler({"headers": {}, "body": json.dumps(invalid_payload)}, None)
        print(f"validate_order -> {resp['statusCode']}")
        print(f"errors: {json.loads(resp['body'])['errors']}")

        # ---- 3. Duplicate order ----
        _banner("3. DUPLICATE ORDER")
        dup_id = "demo-duplicate-order"
        dup_body = {**valid_payload, "order_id": dup_id, "correlation_id": "demo-dup"}
        dup_event = {
            "Records": [
                {"messageId": "d1", "body": json.dumps(dup_body), "receiptHandle": "r1"},
                {"messageId": "d2", "body": json.dumps(dup_body), "receiptHandle": "r2"},
            ]
        }
        result = process_order.lambda_handler(dup_event, None)
        print(f"process_order (same order_id sent twice) -> batchItemFailures={result['batchItemFailures']}")
        scan = table.scan()
        matching = [i for i in scan["Items"] if i["order_id"] == dup_id]
        print(f"DynamoDB items with order_id={dup_id!r}: {len(matching)} (idempotent — not 2)")

        # ---- 4/5/6. Processing failure -> retry -> DLQ ----
        _banner("4-6. PROCESSING FAILURE -> RETRY -> DEAD-LETTER QUEUE")
        failing_body = {
            "order_id": "demo-will-fail",
            "customer_id": "cust-demo-2",
            "items": [{"sku": FORCED_FAILURE_SKU, "quantity": 1, "unit_price": 1.0}],
            "total": 1.0,
            "correlation_id": "demo-fail",
        }
        sqs.send_message(QueueUrl=main_queue["QueueUrl"], MessageBody=json.dumps(failing_body))
        for attempt in (1, 2):
            msgs = _receive_all(sqs, main_queue["QueueUrl"])
            event = {
                "Records": [
                    {"messageId": m["MessageId"], "body": m["Body"], "receiptHandle": m["ReceiptHandle"]}
                    for m in msgs
                ]
            }
            result = process_order.lambda_handler(event, None)
            failures = result["batchItemFailures"]
            print(f"attempt {attempt}: batchItemFailures={failures} (not deleted, retried)")
            time.sleep(1.2)
        # One more receive attempt: this is the one SQS answers by moving the
        # message to the DLQ, since it would be the 3rd delivery attempt
        # against maxReceiveCount=2. Without this call the redrive never
        # actually fires — SQS evaluates maxReceiveCount at receive time.
        remaining = _receive_all(sqs, main_queue["QueueUrl"])
        print(f"main queue after exceeding maxReceiveCount: {len(remaining)} message(s) (expected 0)")
        dlq_messages = _receive_all(sqs, dlq["QueueUrl"])
        print(f"After maxReceiveCount exceeded: {len(dlq_messages)} message(s) on the DLQ")

        _banner("DONE")
        print("All 7 scenarios demonstrated against the real handler code, mocked AWS backend.")


if __name__ == "__main__":
    main()
