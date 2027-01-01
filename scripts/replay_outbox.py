"""Manual recovery for PENDING transactional outbox records.

The outbox publisher normally marks records PUBLISHED, but a record can remain
PENDING after repeated publisher failures (for example an SQS outage) or an
on-failure destination DLQ event. This tool scans PENDING outbox records,
optionally filters by minimum age, and — only when ``--execute`` is passed —
publishes the original stored payload to the orders queue and marks the record
PUBLISHED.

Dry-run is the default. Replay is at-least-once: if SQS accepts a message and
the subsequent DynamoDB update fails, or if the publisher already delivered
the event, replaying can create a duplicate SQS message. Recovery therefore
depends on Phase 5's idempotent downstream consumer.

Usage:
    python scripts/replay_outbox.py --min-age-seconds 300
    python scripts/replay_outbox.py --min-age-seconds 300 --execute
"""
from __future__ import annotations

import argparse
import sys
import time
from decimal import Decimal
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from common.config import aws_region, order_queue_url, outbox_table_name  # noqa: E402
from handlers import outbox_publisher  # noqa: E402

DEFAULT_MIN_AGE_SECONDS = 300


def _parse_non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def _created_at_seconds(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _scan_pending_items(table) -> list[dict]:
    items: list[dict] = []
    scan_kwargs = {
        "FilterExpression": "#status = :pending",
        "ExpressionAttributeNames": {"#status": "status"},
        "ExpressionAttributeValues": {":pending": "PENDING"},
    }
    while True:
        response = table.scan(**scan_kwargs)
        page_items = response.get("Items", [])
        if isinstance(page_items, list):
            items.extend(page_items)
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        scan_kwargs["ExclusiveStartKey"] = last_key
    return items


def find_pending_records(
    table,
    *,
    min_age_seconds: int,
    now: int | None = None,
) -> tuple[list[dict], dict[str, int]]:
    """Return metadata for eligible PENDING records older than the threshold.

    Only non-sensitive identifiers and timestamps are returned; payload data
    is intentionally excluded from the recovery summary model.
    """
    if (
        isinstance(min_age_seconds, bool)
        or not isinstance(min_age_seconds, int)
        or min_age_seconds < 0
    ):
        raise ValueError("min_age_seconds must be a non-negative integer")

    now_ts = int(time.time()) if now is None else int(now)
    cutoff = now_ts - min_age_seconds
    summary = {
        "pending_seen": 0,
        "eligible": 0,
        "skipped_too_new": 0,
        "skipped_invalid_age": 0,
        "skipped_invalid_id": 0,
    }
    eligible: list[dict] = []

    for item in _scan_pending_items(table):
        if not isinstance(item, dict):
            summary["skipped_invalid_id"] += 1
            continue
        summary["pending_seen"] += 1
        created_at = _created_at_seconds(item.get("created_at"))
        if created_at is None:
            summary["skipped_invalid_age"] += 1
            continue
        if created_at > cutoff:
            summary["skipped_too_new"] += 1
            continue
        outbox_id = item.get("outbox_id")
        if not isinstance(outbox_id, str) or not outbox_id:
            summary["skipped_invalid_id"] += 1
            continue
        eligible.append(
            {
                "outbox_id": outbox_id,
                "created_at": created_at,
                "age_seconds": now_ts - created_at,
            }
        )

    summary["eligible"] = len(eligible)
    return eligible, summary


def replay_pending_outbox(
    table,
    *,
    min_age_seconds: int = DEFAULT_MIN_AGE_SECONDS,
    execute: bool = False,
    now: int | None = None,
    sqs_client=None,
    queue_url: str | None = None,
    reporter=print,
) -> dict[str, int | str]:
    """Inspect or replay eligible PENDING outbox records.

    Dry-run is the default; ``execute=True`` is required before anything is
    published or updated. Output intentionally contains only identifiers,
    ages, counts, and error class names — never stored payloads.
    """
    candidates, summary = find_pending_records(
        table, min_age_seconds=min_age_seconds, now=now
    )
    mode = "execute" if execute else "dry-run"
    result: dict[str, int | str] = {
        **summary,
        "mode": mode,
        "would_publish": 0,
        "published": 0,
        "already_published": 0,
        "failed": 0,
    }

    reporter(
        f"mode={mode} min_age_seconds={min_age_seconds} "
        f"pending_seen={summary['pending_seen']} eligible={summary['eligible']} "
        f"skipped_too_new={summary['skipped_too_new']} "
        f"skipped_invalid_age={summary['skipped_invalid_age']} "
        f"skipped_invalid_id={summary['skipped_invalid_id']}"
    )

    for candidate in candidates:
        outbox_id = candidate["outbox_id"]
        if not execute:
            result["would_publish"] += 1
            reporter(
                f"would_publish outbox_id={outbox_id} "
                f"age_seconds={candidate['age_seconds']}"
            )
            continue

        try:
            outcome = outbox_publisher.publish_outbox_record(
                outbox_id,
                table=table,
                sqs_client=sqs_client,
                queue_url=queue_url,
            )
        except Exception as exc:
            result["failed"] += 1
            reporter(f"failed outbox_id={outbox_id} error={type(exc).__name__}")
            continue

        if outcome not in {"published", "already_published"}:
            result["failed"] += 1
            reporter(f"failed outbox_id={outbox_id} error=UnexpectedOutcome")
            continue
        result[outcome] += 1
        reporter(f"{outcome} outbox_id={outbox_id}")

    reporter(
        f"summary mode={mode} pending_seen={summary['pending_seen']} "
        f"eligible={summary['eligible']} would_publish={result['would_publish']} "
        f"published={result['published']} "
        f"already_published={result['already_published']} failed={result['failed']}"
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Inspect or replay PENDING outbox records. Defaults to dry-run; "
            "pass --execute to publish and mark records PUBLISHED."
        )
    )
    parser.add_argument(
        "--min-age-seconds",
        type=_parse_non_negative_int,
        default=DEFAULT_MIN_AGE_SECONDS,
        help=(
            "Only consider PENDING records at least this old "
            f"(default: {DEFAULT_MIN_AGE_SECONDS})"
        ),
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually publish eligible records and mark them PUBLISHED",
    )
    args = parser.parse_args(argv)

    try:
        table = boto3.resource("dynamodb", region_name=aws_region()).Table(
            outbox_table_name()
        )
        sqs_client = None
        queue_url = None
        if args.execute:
            sqs_client = boto3.client("sqs", region_name=aws_region())
            queue_url = order_queue_url()
        result = replay_pending_outbox(
            table,
            min_age_seconds=args.min_age_seconds,
            execute=args.execute,
            sqs_client=sqs_client,
            queue_url=queue_url,
        )
    except Exception as exc:
        print(f"replay_outbox failed: {type(exc).__name__}", file=sys.stderr)
        return 1

    return 1 if result["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
