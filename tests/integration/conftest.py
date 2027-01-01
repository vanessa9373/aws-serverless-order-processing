import os

import boto3
import pytest
from moto import mock_aws


@pytest.fixture(autouse=True)
def aws_credentials():
    """moto still expects boto3 to find *some* credentials, even fake ones."""
    os.environ["AWS_ACCESS_KEY_ID"] = "testing"
    os.environ["AWS_SECRET_ACCESS_KEY"] = "testing"
    os.environ["AWS_SECURITY_TOKEN"] = "testing"
    os.environ["AWS_SESSION_TOKEN"] = "testing"
    os.environ["AWS_REGION"] = "us-east-1"


def _create_flash_tables(dynamodb, dynamodb_client):
    inventory = dynamodb.create_table(
        TableName="inventory",
        KeySchema=[
            {"AttributeName": "sale_id", "KeyType": "HASH"},
            {"AttributeName": "sku", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "sale_id", "AttributeType": "S"},
            {"AttributeName": "sku", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    inventory.wait_until_exists()

    idempotency = dynamodb.create_table(
        TableName="idempotency",
        KeySchema=[
            {"AttributeName": "sale_id", "KeyType": "HASH"},
            {"AttributeName": "idempotency_key", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "sale_id", "AttributeType": "S"},
            {"AttributeName": "idempotency_key", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    idempotency.wait_until_exists()
    dynamodb_client.update_time_to_live(
        TableName="idempotency",
        TimeToLiveSpecification={"Enabled": True, "AttributeName": "expires_at"},
    )

    outbox = dynamodb.create_table(
        TableName="outbox",
        KeySchema=[{"AttributeName": "outbox_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "outbox_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
        StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"},
    )
    outbox.wait_until_exists()

    return {
        "inventory_table": inventory,
        "idempotency_table": idempotency,
        "outbox_table": outbox,
    }


def _set_flash_table_env_vars():
    os.environ["INVENTORY_TABLE_NAME"] = "inventory"
    os.environ["IDEMPOTENCY_TABLE_NAME"] = "idempotency"
    os.environ["OUTBOX_TABLE_NAME"] = "outbox"


@pytest.fixture
def aws_pipeline(aws_credentials):
    """Builds the real AWS resource topology (SQS + DLQ with a redrive
    policy, DynamoDB tables with Streams enabled, SNS topic subscribed to
    a verification queue) inside moto's mock, and points the handlers'
    env-var config at the resources moto just created.

    Yields a dict of boto3 clients/resources + identifiers so tests can
    both drive the pipeline and assert against it directly.
    """
    with mock_aws():
        sqs = boto3.client("sqs", region_name="us-east-1")
        dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
        dynamodb_client = boto3.client("dynamodb", region_name="us-east-1")
        sns = boto3.client("sns", region_name="us-east-1")

        dlq = sqs.create_queue(QueueName="orders-dlq")
        dlq_arn = sqs.get_queue_attributes(QueueUrl=dlq["QueueUrl"], AttributeNames=["QueueArn"])[
            "Attributes"
        ]["QueueArn"]

        main_queue = sqs.create_queue(
            QueueName="orders-queue",
            Attributes={
                "RedrivePolicy": (f'{{"deadLetterTargetArn": "{dlq_arn}", "maxReceiveCount": "2"}}'),
                "VisibilityTimeout": "1",
            },
        )

        table = dynamodb.create_table(
            TableName="orders",
            KeySchema=[{"AttributeName": "order_id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "order_id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
            StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_AND_OLD_IMAGES"},
        )
        table.wait_until_exists()

        flash_tables = _create_flash_tables(dynamodb, dynamodb_client)

        topic = sns.create_topic(Name="order-notifications")
        verification_queue = sqs.create_queue(QueueName="notification-verification-queue")
        verification_queue_arn = sqs.get_queue_attributes(
            QueueUrl=verification_queue["QueueUrl"], AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        sns.subscribe(
            TopicArn=topic["TopicArn"],
            Protocol="sqs",
            Endpoint=verification_queue_arn,
        )

        os.environ["ORDER_QUEUE_URL"] = main_queue["QueueUrl"]
        os.environ["ORDERS_TABLE_NAME"] = "orders"
        _set_flash_table_env_vars()
        os.environ["ORDER_NOTIFICATIONS_TOPIC_ARN"] = topic["TopicArn"]

        yield {
            "sqs": sqs,
            "dynamodb": dynamodb,
            "sns": sns,
            "table": table,
            "main_queue_url": main_queue["QueueUrl"],
            "dlq_url": dlq["QueueUrl"],
            "verification_queue_url": verification_queue["QueueUrl"],
            "topic_arn": topic["TopicArn"],
            **flash_tables,
        }


@pytest.fixture
def flash_tables(aws_credentials):
    """Creates the Phase 1 flash-sale DynamoDB tables inside moto and points
    the lazy config accessors at them."""
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
        dynamodb_client = boto3.client("dynamodb", region_name="us-east-1")
        tables = _create_flash_tables(dynamodb, dynamodb_client)
        _set_flash_table_env_vars()
        yield {"dynamodb": dynamodb, **tables}


@pytest.fixture
def inventory_table(flash_tables):
    return flash_tables["inventory_table"]


@pytest.fixture
def idempotency_table(flash_tables):
    return flash_tables["idempotency_table"]


@pytest.fixture
def outbox_table(flash_tables):
    return flash_tables["outbox_table"]
