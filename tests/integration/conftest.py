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


@pytest.fixture
def aws_pipeline(aws_credentials):
    """Builds the real AWS resource topology (SQS + DLQ with a redrive
    policy, DynamoDB table with Streams enabled, SNS topic subscribed to
    a verification queue) inside moto's mock, and points the handlers'
    env-var config at the resources moto just created.

    Yields a dict of boto3 clients/resources + identifiers so tests can
    both drive the pipeline and assert against it directly.
    """
    with mock_aws():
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
                "RedrivePolicy": (f'{{"deadLetterTargetArn": "{dlq_arn}", "maxReceiveCount": "2"}}'),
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
        }
