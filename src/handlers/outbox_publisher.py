"""DynamoDB Streams consumer that publishes transactional outbox events to SQS.

Each ``INSERT`` on the outbox table triggers a strongly consistent GetItem for
the current outbox record. ``PUBLISHED`` records are skipped; ``PENDING``
records have their stored JSON payload sent verbatim to the existing orders
queue and are then conditionally updated to ``PUBLISHED``. Delivery is
at-least-once: if SQS accepts a message but the DynamoDB update fails, a retry
publishes the same payload again. Phase 5's downstream consumer must therefore
be idempotent.

``MODIFY`` and ``REMOVE`` stream events are ignored so the publisher's own
status update does not trigger another publisher invocation.
"""
from __future__ import annotations

import json
import time

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from common.config import aws_region, order_queue_url, outbox_table_name
from common.logging_utils import get_logger

logger = get_logger(__name__)

IGNORED_EVENT_NAMES = {"MODIFY", "REMOVE"}
STATUS_PENDING = "PENDING"
STATUS_PUBLISHED = "PUBLISHED"


class OutboxPublisherError(Exception):
    """Raised for malformed stream/outbox records or unrecoverable state."""


def _outbox_table():
    return boto3.resource("dynamodb", region_name=aws_region()).Table(outbox_table_name())


def _sqs_client():
    return boto3.client("sqs", region_name=aws_region())


def get_outbox_record(outbox_id: str, *, table=None) -> dict | None:
    """Return the current outbox item using a strongly consistent read."""
    target = table if table is not None else _outbox_table()
    response = target.get_item(Key={"outbox_id": outbox_id}, ConsistentRead=True)
    return response.get("Item")


def _validated_payload(record: dict, outbox_id: str) -> str:
    payload = record.get("payload")
    if not isinstance(payload, str) or not payload.strip():
        raise OutboxPublisherError(f"Outbox record {outbox_id!r} has no payload")
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError) as exc:
        raise OutboxPublisherError(
            f"Outbox record {outbox_id!r} payload is not valid JSON"
        ) from exc
    if not isinstance(parsed, dict):
        raise OutboxPublisherError(
            f"Outbox record {outbox_id!r} payload must be a JSON object"
        )
    return payload


def _error_code(exc: ClientError) -> str | None:
    code = exc.response.get("Error", {}).get("Code")
    return str(code) if code is not None else None


def publish_outbox_record(
    outbox_id: str,
    *,
    table=None,
    sqs_client=None,
    queue_url: str | None = None,
) -> str:
    """Publish one outbox record to SQS if it is ``PENDING``.

    Returns ``"published"`` after successful SQS delivery and conditional
    update, or ``"already_published"`` when the record is already
    ``PUBLISHED`` (including another invocation winning the conditional
    status update after this invocation sent the message).

    Raises on missing/malformed records, unsupported status, SQS failure, or
    DynamoDB update failure. The SQS message body is the exact JSON payload
    string stored in the outbox record.
    """
    if not isinstance(outbox_id, str) or not outbox_id:
        raise OutboxPublisherError("outbox_id must be a non-empty string")

    target = table if table is not None else _outbox_table()
    record = get_outbox_record(outbox_id, table=target)
    if record is None:
        raise OutboxPublisherError(f"Outbox record {outbox_id!r} not found")

    status = record.get("status")
    if status == STATUS_PUBLISHED:
        logger.info("Skipping already-published outbox record %s", outbox_id)
        return "already_published"
    if status != STATUS_PENDING:
        raise OutboxPublisherError(
            f"Outbox record {outbox_id!r} has unsupported status {status!r}"
        )

    payload = _validated_payload(record, outbox_id)
    sqs = sqs_client if sqs_client is not None else _sqs_client()
    destination_queue_url = queue_url if queue_url is not None else order_queue_url()

    sqs.send_message(QueueUrl=destination_queue_url, MessageBody=payload)

    now = int(time.time())
    try:
        target.update_item(
            Key={"outbox_id": outbox_id},
            UpdateExpression=(
                "SET #status = :published, published_at = :published_at, "
                "updated_at = :updated_at"
            ),
            ConditionExpression="#status = :pending",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":pending": STATUS_PENDING,
                ":published": STATUS_PUBLISHED,
                ":published_at": now,
                ":updated_at": now,
            },
        )
    except ClientError as exc:
        if _error_code(exc) == "ConditionalCheckFailedException":
            current = get_outbox_record(outbox_id, table=target)
            if isinstance(current, dict) and current.get("status") == STATUS_PUBLISHED:
                logger.info(
                    "Outbox record %s was already marked PUBLISHED concurrently",
                    outbox_id,
                )
                return "already_published"
            raise OutboxPublisherError(
                f"Outbox record {outbox_id!r} changed state during publish"
            ) from exc
        raise

    logger.info("Published outbox record %s", outbox_id)
    return "published"


def _deserialize_new_image(new_image: object) -> dict:
    if not isinstance(new_image, dict):
        raise OutboxPublisherError("DynamoDB stream record is missing NewImage")
    try:
        deserialized = TypeDeserializer().deserialize({"M": new_image})
    except Exception as exc:
        raise OutboxPublisherError("Malformed DynamoDB stream NewImage") from exc
    if not isinstance(deserialized, dict):
        raise OutboxPublisherError("Malformed DynamoDB stream NewImage")
    return deserialized


def _extract_sequence_number(record: dict) -> str | None:
    dynamodb = record.get("dynamodb")
    if isinstance(dynamodb, dict):
        sequence_number = dynamodb.get("SequenceNumber")
        if isinstance(sequence_number, str) and sequence_number:
            return sequence_number
    sequence_number = record.get("SequenceNumber")
    if isinstance(sequence_number, str) and sequence_number:
        return sequence_number
    return None


def _process_record(record: dict) -> str | None:
    event_name = record.get("eventName")
    if event_name in IGNORED_EVENT_NAMES:
        return None
    if event_name != "INSERT":
        raise OutboxPublisherError(f"Unsupported stream event type: {event_name!r}")

    dynamodb = record.get("dynamodb")
    if not isinstance(dynamodb, dict):
        raise OutboxPublisherError("DynamoDB stream record is missing its dynamodb payload")
    new_image = _deserialize_new_image(dynamodb.get("NewImage"))
    outbox_id = new_image.get("outbox_id")
    if not isinstance(outbox_id, str) or not outbox_id.strip():
        raise OutboxPublisherError("DynamoDB stream record is missing outbox_id")
    return publish_outbox_record(outbox_id)


def lambda_handler(event: dict, context: object = None) -> dict:
    """Process DynamoDB Stream records in order with partial-batch failures.

    Stops at the first failed record and returns its DynamoDB
    ``SequenceNumber`` (never the ``eventID``) as the checkpoint. Records
    already processed in the batch stay ``PUBLISHED`` so a retry skips them.
    """
    if not isinstance(event, dict):
        raise OutboxPublisherError("Stream event must be a JSON object")
    records = event.get("Records")
    if not isinstance(records, list):
        raise OutboxPublisherError("Stream event is missing a Records list")

    batch_item_failures: list[dict[str, str]] = []
    for record in records:
        if not isinstance(record, dict):
            raise OutboxPublisherError("Stream record must be a JSON object")
        if record.get("eventName") in IGNORED_EVENT_NAMES:
            continue

        sequence_number = _extract_sequence_number(record)
        try:
            _process_record(record)
        except Exception:
            if sequence_number is None:
                logger.exception(
                    "Outbox stream record failed and has no SequenceNumber; failing invocation"
                )
                raise
            logger.exception(
                "Outbox stream record failed; returning SequenceNumber %s as batch checkpoint",
                sequence_number,
            )
            batch_item_failures.append({"itemIdentifier": sequence_number})
            break

    return {"batchItemFailures": batch_item_failures}
