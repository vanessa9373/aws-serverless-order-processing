# ADR-006: Notification Failure Handling and Separate Operational Alerting

- Status: Accepted (Phase 8.2). Terraform is statically validated and the
  handlers are tested against moto/local harnesses; this configuration has
  never been deployed to AWS.

## Context

Two operational gaps existed after Phase 8.1:

1. `notify` read the `orders` DynamoDB stream and published SNS notifications,
   but returned only a count and had no failure policy. A malformed stream
   record or SNS publish failure either aborted the invocation without an
   explicit partial-batch checkpoint or, for malformed records the old
   deserializer could not process, could be reported only as a generic Lambda
   error. The event source mapping had no `ReportBatchItemFailures` response
   type, retry limits, or on-failure destination.
2. Every CloudWatch alarm published to the customer-facing
   `order-notifications` SNS topic. Operational alarm traffic could reach
   customer notification subscribers, customer notifications shared a channel
   with alarms, and there was no distinct operations alert topic or documented
   email-confirmation expectation.

## Decision

### Dedicated operational alert topic

- Terraform creates a separate encrypted SNS topic
  `aws_sns_topic.order_operations_alerts`
  (`${var.project_name}-${var.environment}-order-operations-alerts`, KMS
  `alias/aws/sns`, standard tags). All `aws_cloudwatch_metric_alarm` resources
  publish **only** to this topic through `alarm_actions`. No alarm references
  `order_notifications`.
- Customer order notifications remain on `aws_sns_topic.order_notifications`
  with the same JSON payload (`order_id`, `customer_id`, `total`, `status`) and
  `correlation_id` message attribute. No operational alarm is published there,
  and no customer notification is published to the operational topic.
- Operational alarm configuration contains only CloudWatch resource/metric
  metadata and descriptive remediation text. Alarm names, descriptions, and
  SNS alarm payloads do not include customer names, email addresses, phone
  numbers, addresses, or other customer PII. `notify_errors` points operators
  to CloudWatch Logs with `correlation_id`/`order_id` for investigation; those
  identifiers are not customer PII and are not embedded in the alarm itself.
- `aws_sns_topic_subscription.ops_email` is optional. `count` is `1` only when
  `trimspace(var.alarm_notification_email) != ""`; the default `""` (and a
  whitespace-only value) creates no subscription. In that case alarms still
  publish to the SNS topic, but there is no email recipient and no claim that a
  human receives an alert. When an address is supplied, AWS email
  subscriptions require the recipient to confirm the subscription through the
  link AWS emails before alerts are delivered; Terraform does not and cannot
  auto-confirm it. Documentation states this explicitly.

Alarms routed to the operational topic cover the orders DLQ, `process_order`
errors, API Gateway 4xx rate, outbox publisher errors/throttles/iterator
age/DLQ, and notification errors/iterator age/DLQ.

### Notification DynamoDB Streams failure handling

- `handlers.notify.lambda_handler` processes stream records in order and
  returns `{"batchItemFailures": [...]}`.
- Filtering is unchanged: legacy `INSERT` records whose status is `confirmed`
  publish; flash `MODIFY` transitions from `queued` to `confirmed` publish; all
  other inserts, unrelated `MODIFY` transitions, already-confirmed updates, and
  `REMOVE` records are ignored without failure. Irrelevant records do not even
  initialize the SNS client.
- Any failure while parsing a record that should be evaluated or publishing to
  SNS stops the batch immediately. If the record has a DynamoDB
  `dynamodb.SequenceNumber`, the handler returns that value as
  `batchItemFailures[].itemIdentifier` (never `eventID`). Records earlier in the
  batch that already published stay checkpointed and are not republished by
  the retry; Lambda retries from the failed sequence number onward. If a
  failure has no usable `SequenceNumber`, the invocation fails loudly rather
  than returning a fake/empty success. Invalid top-level stream event shapes
  also raise.
- The `notify_from_dynamodb_streams` event source mapping is configured with:

  | Setting | Value |
  |---|---|
  | Source | orders DynamoDB stream |
  | Starting position | `LATEST` |
  | Batch size | 10 |
  | Function response types | `ReportBatchItemFailures` |
  | Maximum retry attempts | 5 |
  | Maximum record age | 3600 seconds |
  | Bisect batch on function error | enabled |
  | On-failure destination | standard SQS `notification_dlq` |

- `notification_dlq` (`${project_name}-${environment}-notification-dlq`) is a
  standard (non-FIFO) SQS queue with SSE-SQS (`sqs_managed_sse_enabled = true`),
  14-day message retention, and standard tags. Failed/exhausted stream records
  are delivered to its `on_failure` destination; the destination record is
  Lambda invocation/stream metadata, not a copy of the order payload. The
  notification DLQ alarm publishes to the operational alert topic.
- The `notify` IAM role remains least-privilege: read the orders stream,
  `sns:Publish` only to the customer `order_notifications` topic,
  `sqs:SendMessage` only to `notification_dlq`, its own CloudWatch Logs, and
  X-Ray. It has no permission to receive/delete from the DLQ, no permission on
  the orders queue, and no permission to publish to the operational alert
  topic.

### Delivery semantics: at-least-once, never exactly-once

Notifications are **at-least-once**. DynamoDB Streams can redeliver records,
Lambda retries a failed batch from the failed `SequenceNumber` checkpoint, and
SNS delivery itself is at-least-once. A record may be published before an
invocation is retried (for example if SNS accepted the publish but the
invocation failed before checkpointing, or on concurrent/stream redelivery),
and a downstream subscriber may receive duplicate notifications. The system
therefore does not claim exactly-once notification delivery. Downstream
consumers must deduplicate by `order_id`, for example by treating the first
confirmed notification for an order as authoritative and ignoring repeats.

## Alternatives considered

- **Keep alarms on the customer notification topic.** Rejected: mixes
  operational and customer traffic, can leak alarm metadata to customer
  subscribers, and can send customer notifications to an ops mailbox.
- **Deliver operational alarms by email by default.** Rejected: no committed
  recipient address, and AWS email subscriptions require manual confirmation.
  Making the subscription optional and documenting the empty-default behavior
  avoids implying alert delivery that does not exist.
- **Return a count and let Lambda use its default stream retry behavior.**
  Rejected: without `ReportBatchItemFailures`, one failed record can force
  redelivery of the whole batch and lose the precise checkpoint; without a
  retry limit and on-failure destination, failures are harder to inspect and
  recover. This mirrors the outbox publisher's Phase 4 mapping (ADR-004).
- **Attempt exactly-once notification delivery.** Rejected: SNS and Lambda
  stream processing are at-least-once; claiming exactly-once would require
  consumer-side idempotency/deduplication anyway and would be inaccurate.

## Consequences

- Customer notification subscribers no longer receive operational alarms, and
  operational alerting is isolated on its own KMS-encrypted SNS topic.
- By default (`alarm_notification_email = ""`) alarms publish only to the
  operational SNS topic and no email is sent. A real deployment must configure
  and manually confirm an email subscription or attach another subscriber
  (for example an on-call/paging integration) if alert delivery is required.
- Failed notification records are retried up to 5 times/1 hour (bisected on
  batch function errors) and then sent to `notification_dlq`, where an alarm
  surfaces them on the operational topic. `tests/integration/test_notify.py`
  covers publish failures, malformed records, stop-at-first-failure
  checkpoints, retry preserving earlier publishes, irrelevant events, and
  missing-sequence failure; `tests/unit/test_terraform_notifications.py` pins
  the topic separation, alarm routing, optional email guard, DLQ policy, IAM
  scoping, and event source mapping configuration.
- Notification delivery remains at-least-once; duplicates are possible and
  consumers must deduplicate by `order_id`.
- There is no automated notification replay script. On-failure destination
  messages carry stream/invocation metadata rather than the order payload; the
  operations runbook describes manual investigation and controlled recovery.
- The managed AWS behavior of DynamoDB Streams retries, on-failure delivery to
  `notification_dlq`, SNS fan-out, and email subscription confirmation is
  statically validated but not verified in a live account (this project has
  never been deployed).
