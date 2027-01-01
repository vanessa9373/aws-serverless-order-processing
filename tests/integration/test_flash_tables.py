import boto3

from common import config


def test_flash_table_fixtures_match_schema(inventory_table, idempotency_table, outbox_table):
    client = boto3.client("dynamodb", region_name="us-east-1")

    inventory = client.describe_table(TableName=inventory_table.name)["Table"]
    assert inventory["KeySchema"] == [
        {"AttributeName": "sale_id", "KeyType": "HASH"},
        {"AttributeName": "sku", "KeyType": "RANGE"},
    ]
    assert inventory["BillingModeSummary"]["BillingMode"] == "PAY_PER_REQUEST"

    idempotency = client.describe_table(TableName=idempotency_table.name)["Table"]
    assert idempotency["KeySchema"] == [
        {"AttributeName": "sale_id", "KeyType": "HASH"},
        {"AttributeName": "idempotency_key", "KeyType": "RANGE"},
    ]
    ttl = client.describe_time_to_live(TableName=idempotency_table.name)["TimeToLiveDescription"]
    assert ttl["TimeToLiveStatus"] == "ENABLED"
    assert ttl["AttributeName"] == "expires_at"

    outbox = client.describe_table(TableName=outbox_table.name)["Table"]
    assert outbox["KeySchema"] == [{"AttributeName": "outbox_id", "KeyType": "HASH"}]
    assert outbox["StreamSpecification"] == {
        "StreamEnabled": True,
        "StreamViewType": "NEW_IMAGE",
    }

    assert config.inventory_table_name() == "inventory"
    assert config.idempotency_table_name() == "idempotency"
    assert config.outbox_table_name() == "outbox"


def test_aws_pipeline_exposes_flash_tables_and_updated_orders_stream(aws_pipeline):
    assert {"inventory_table", "idempotency_table", "outbox_table"} <= set(aws_pipeline)

    client = boto3.client("dynamodb", region_name="us-east-1")
    orders = client.describe_table(TableName="orders")["Table"]
    assert orders["KeySchema"] == [{"AttributeName": "order_id", "KeyType": "HASH"}]
    assert orders["StreamSpecification"]["StreamViewType"] == "NEW_AND_OLD_IMAGES"
