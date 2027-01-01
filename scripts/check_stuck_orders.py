"""Detect stuck FlashRush orders without relying on SQS queue age alone.

The script inspects three distinct states:

1. ``orders`` table records still in ``queued`` status older than a threshold
   (covers orders whose outbox event never reached the queue or whose
   processing never finalized them).
2. ``outbox`` table records still ``PENDING`` older than a threshold (covers
   unpublished outbox events that stream processing did not deliver).
3. ``orders_dlq`` message depth (orders that exhausted processing retries;
   the existing ``dlq-not-empty`` alarm already alarms on this, and the script
   reports it for a point-in-time stuck-order view).

It is read-only by default. With ``--publish-metrics`` it publishes counts
(never identifiers) to CloudWatch: ``PendingOutboxEvents`` in the
``FlashRush/Business`` namespace and ``StuckQueuedOrders`` /
``StuckPendingOutboxEvents`` in ``FlashRush/Operational``. No scheduler or
other AWS resource is created by this repository; schedule this script
externally if periodic detection is required. ``--fail-on-findings`` returns
exit code 1 when any finding exists, which is useful for a scheduled job.

Scans project only status/timestamps/identifiers used for reporting; payloads
and customer fields are never read into the result.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from decimal import Decimal

import boto3

DEFAULT_PROJECT_NAME = "order-processing"
DEFAULT_ENVIRONMENT = "dev"
DEFAULT_QUEUED_AGE_SECONDS = 900
DEFAULT_OUTBOX_AGE_SECONDS = 300
MAX_SAMPLES = 20

BUSINESS_NAMESPACE = "FlashRush/Business"
OPERATIONAL_NAMESPACE = "FlashRush/Operational"

QUEUED_STATUS = "queued"
PENDING_STATUS = "PENDING"


def _parse_non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _as_timestamp(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _validate_threshold(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def _scan_filtered_items(table, *, status_value: str, projection: str) -> list[dict]:
    items: list[dict] = []
    scan_kwargs = {
        "FilterExpression": "#status = :status",
        "ExpressionAttributeNames": {"#status": "status"},
        "ExpressionAttributeValues": {":status": status_value},
        "ProjectionExpression": projection,
    }
    while True:
        response = table.scan(**scan_kwargs)
        page_items = response.get("Items", [])
        if isinstance(page_items, list):
            items.extend(item for item in page_items if isinstance(item, dict))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
    return items


def scan_queued_orders(
    table,
    *,
    stale_after_seconds: int,
    now: int | None = None,
    max_samples: int = MAX_SAMPLES,
) -> dict:
    """Return counts and bounded samples for old ``queued`` orders."""
    threshold = _validate_threshold(stale_after_seconds, "stale_after_seconds")
    now_ts = int(time.time()) if now is None else int(now)
    cutoff = now_ts - threshold

    items = _scan_filtered_items(
        table,
        status_value=QUEUED_STATUS,
        projection="order_id, created_at",
    )
    skipped_invalid_age = 0
    skipped_invalid_id = 0
    stale: list[dict] = []
    oldest_age: int | None = None

    for item in items:
        created_at = _as_timestamp(item.get("created_at"))
        if created_at is None:
            skipped_invalid_age += 1
            continue
        age = max(now_ts - created_at, 0)
        if oldest_age is None or age > oldest_age:
            oldest_age = age
        if created_at > cutoff:
            continue
        order_id = item.get("order_id")
        if not isinstance(order_id, str) or not order_id:
            skipped_invalid_id += 1
            continue
        stale.append(
            {
                "order_id": order_id,
                "created_at": created_at,
                "age_seconds": age,
            }
        )

    stale.sort(key=lambda entry: (-entry["age_seconds"], entry["order_id"]))
    return {
        "queued_seen": len(items),
        "stale_queued": len(stale),
        "skipped_invalid_age": skipped_invalid_age,
        "skipped_invalid_id": skipped_invalid_id,
        "oldest_queued_age_seconds": oldest_age,
        "samples": stale[: max(0, max_samples)],
    }


def scan_pending_outbox(
    table,
    *,
    stale_after_seconds: int,
    now: int | None = None,
    max_samples: int = MAX_SAMPLES,
) -> dict:
    """Return counts and bounded samples for old ``PENDING`` outbox records."""
    threshold = _validate_threshold(stale_after_seconds, "stale_after_seconds")
    now_ts = int(time.time()) if now is None else int(now)
    cutoff = now_ts - threshold

    items = _scan_filtered_items(
        table,
        status_value=PENDING_STATUS,
        projection="outbox_id, order_id, created_at",
    )
    skipped_invalid_age = 0
    skipped_invalid_id = 0
    stale: list[dict] = []
    oldest_age: int | None = None

    for item in items:
        created_at = _as_timestamp(item.get("created_at"))
        if created_at is None:
            skipped_invalid_age += 1
            continue
        age = max(now_ts - created_at, 0)
        if oldest_age is None or age > oldest_age:
            oldest_age = age
        if created_at > cutoff:
            continue
        outbox_id = item.get("outbox_id")
        if not isinstance(outbox_id, str) or not outbox_id:
            skipped_invalid_id += 1
            continue
        sample = {
            "outbox_id": outbox_id,
            "created_at": created_at,
            "age_seconds": age,
        }
        order_id = item.get("order_id")
        if isinstance(order_id, str) and order_id:
            sample["order_id"] = order_id
        stale.append(sample)

    stale.sort(key=lambda entry: (-entry["age_seconds"], entry["outbox_id"]))
    return {
        "pending_seen": len(items),
        "stale_pending": len(stale),
        "skipped_invalid_age": skipped_invalid_age,
        "skipped_invalid_id": skipped_invalid_id,
        "oldest_pending_age_seconds": oldest_age,
        "samples": stale[: max(0, max_samples)],
    }


def read_dlq_depth(sqs_client, queue_url: str) -> dict:
    """Return visible/not-visible/delayed/total counts for the orders DLQ."""
    if not isinstance(queue_url, str) or not queue_url:
        raise ValueError("queue_url must be a non-empty string")
    attributes = sqs_client.get_queue_attributes(
        QueueUrl=queue_url,
        AttributeNames=[
            "ApproximateNumberOfMessages",
            "ApproximateNumberOfMessagesNotVisible",
            "ApproximateNumberOfMessagesDelayed",
        ],
    ).get("Attributes", {})

    def _count(name: str) -> int:
        try:
            return max(int(attributes.get(name, 0)), 0)
        except (TypeError, ValueError):
            return 0

    visible = _count("ApproximateNumberOfMessages")
    not_visible = _count("ApproximateNumberOfMessagesNotVisible")
    delayed = _count("ApproximateNumberOfMessagesDelayed")
    return {
        "visible": visible,
        "not_visible": not_visible,
        "delayed": delayed,
        "total": visible + not_visible + delayed,
    }


def check_stuck_orders(
    *,
    orders_table,
    outbox_table,
    sqs_client,
    orders_dlq_url: str,
    queued_stale_after_seconds: int,
    outbox_stale_after_seconds: int,
    environment: str,
    now: int | None = None,
) -> dict:
    """Collect stuck-order findings from DynamoDB and the processing DLQ."""
    if not isinstance(environment, str) or not environment.strip():
        raise ValueError("environment must be a non-empty string")
    now_ts = int(time.time()) if now is None else int(now)
    queued = scan_queued_orders(
        orders_table,
        stale_after_seconds=queued_stale_after_seconds,
        now=now_ts,
    )
    pending = scan_pending_outbox(
        outbox_table,
        stale_after_seconds=outbox_stale_after_seconds,
        now=now_ts,
    )
    dlq = read_dlq_depth(sqs_client, orders_dlq_url)
    return {
        "environment": environment.strip(),
        "checked_at": now_ts,
        "thresholds": {
            "queued_orders_stale_after_seconds": queued_stale_after_seconds,
            "pending_outbox_stale_after_seconds": outbox_stale_after_seconds,
        },
        "queued_orders": queued,
        "pending_outbox": pending,
        "processing_dlq": dlq,
        "has_findings": bool(
            queued["stale_queued"] or pending["stale_pending"] or dlq["total"]
        ),
    }


def build_metric_data(result: dict) -> list[dict]:
    """Build count-only PutMetricData payloads; no identifiers are included."""
    environment = result["environment"]
    dimensions = [{"Name": "Environment", "Value": environment}]
    return [
        {
            "Namespace": BUSINESS_NAMESPACE,
            "MetricData": [
                {
                    "MetricName": "PendingOutboxEvents",
                    "Dimensions": dimensions,
                    "Value": float(result["pending_outbox"]["pending_seen"]),
                    "Unit": "Count",
                }
            ],
        },
        {
            "Namespace": OPERATIONAL_NAMESPACE,
            "MetricData": [
                {
                    "MetricName": "StuckQueuedOrders",
                    "Dimensions": dimensions,
                    "Value": float(result["queued_orders"]["stale_queued"]),
                    "Unit": "Count",
                },
                {
                    "MetricName": "StuckPendingOutboxEvents",
                    "Dimensions": dimensions,
                    "Value": float(result["pending_outbox"]["stale_pending"]),
                    "Unit": "Count",
                },
            ],
        },
    ]


def publish_metrics(cloudwatch_client, result: dict) -> None:
    for payload in build_metric_data(result):
        cloudwatch_client.put_metric_data(**payload)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Report old queued orders, old PENDING outbox records, and orders DLQ "
            "depth. Read-only unless --publish-metrics is passed."
        )
    )
    parser.add_argument("--project-name", default=DEFAULT_PROJECT_NAME)
    parser.add_argument("--environment", default=os.environ.get("ENVIRONMENT", DEFAULT_ENVIRONMENT))
    parser.add_argument("--region", default=os.environ.get("AWS_REGION", "us-east-1"))
    parser.add_argument(
        "--queued-age-seconds",
        type=_parse_non_negative_int,
        default=DEFAULT_QUEUED_AGE_SECONDS,
    )
    parser.add_argument(
        "--outbox-age-seconds",
        type=_parse_non_negative_int,
        default=DEFAULT_OUTBOX_AGE_SECONDS,
    )
    parser.add_argument("--orders-table-name", default=None)
    parser.add_argument("--outbox-table-name", default=None)
    parser.add_argument("--orders-dlq-url", default=None)
    parser.add_argument(
        "--publish-metrics",
        action="store_true",
        help="Publish count-only pending/stuck metrics to CloudWatch",
    )
    parser.add_argument(
        "--fail-on-findings",
        action="store_true",
        help="Exit with status 1 if any stuck order/outbox/DLQ finding exists",
    )
    args = parser.parse_args(argv)

    prefix = f"{args.project_name}-{args.environment}"
    orders_table_name = args.orders_table_name or f"{prefix}-orders"
    outbox_table_name = args.outbox_table_name or f"{prefix}-outbox"

    try:
        dynamodb = boto3.resource("dynamodb", region_name=args.region)
        sqs = boto3.client("sqs", region_name=args.region)
        orders_dlq_url = args.orders_dlq_url
        if not orders_dlq_url:
            orders_dlq_url = sqs.get_queue_url(QueueName=f"{prefix}-orders-dlq")["QueueUrl"]
        result = check_stuck_orders(
            orders_table=dynamodb.Table(orders_table_name),
            outbox_table=dynamodb.Table(outbox_table_name),
            sqs_client=sqs,
            orders_dlq_url=orders_dlq_url,
            queued_stale_after_seconds=args.queued_age_seconds,
            outbox_stale_after_seconds=args.outbox_age_seconds,
            environment=args.environment,
        )
        print(json.dumps(result, sort_keys=True))
        if args.publish_metrics:
            cloudwatch = boto3.client("cloudwatch", region_name=args.region)
            publish_metrics(cloudwatch, result)
    except Exception as exc:
        print(f"check_stuck_orders failed: {type(exc).__name__}", file=sys.stderr)
        return 1

    if args.fail_on_findings and result["has_findings"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
