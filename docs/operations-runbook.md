# Operations Runbook

> This runbook describes procedures for a deployed instance of this system. Nothing is
> currently deployed (`docs/deployment.md`) — this documents the intended operational
> process, written before deployment, not derived from real incident history. Dashboard,
> alarm, metric-filter, and stuck-order-script behavior has been validated statically and
> with mocked tests only, not against a live AWS account.

## Operational alert routing and email confirmation

- All 14 CloudWatch alarms publish **only** to the dedicated operational SNS topic
  `${project_name}-${environment}-order-operations-alerts`
  (`aws_sns_topic.order_operations_alerts`), never to the customer-facing
  `order-notifications` topic. Alarm messages contain CloudWatch resource/metric metadata and
  remediation text only; they do not include customer PII.
- **Email is optional and off by default.** `alarm_notification_email` defaults to `""`.
  When it is empty or whitespace, Terraform creates no `ops_email` subscription: alarms still
  publish to the SNS topic, but no email is sent and no human is paged. Do not treat an empty
  setting as successful alert delivery.
- If `alarm_notification_email` is set, AWS sends a subscription-confirmation email to that
  address. Somebody must click the confirmation link before alerts are delivered; Terraform
  does not auto-confirm email subscriptions. Check the SNS subscription status (`PendingConfirmation`
  vs. `Confirmed`) and use another subscriber such as a paging/Slack integration in production
  if email alone is not sufficient.
- The topic ARN, notification DLQ URL, and dashboard name are exposed as Terraform outputs
  (`order_operations_alerts_topic_arn`, `notification_dlq_url`,
  `cloudwatch_dashboard_name`).

## Observability dashboard and business metrics

- Open the CloudWatch dashboard named by the `cloudwatch_dashboard_name` output
  (`${project_name}-${environment}-flashrush`). It has one instance per environment.
  - **A. API Gateway** — request count, 4xx, 5xx, average/P95 latency, and
    `ApiGateway429Count` (from the access-log metric filter; no data until a 429 is logged).
  - **B. Lambda** — all eight functions' invocations, errors, throttles, average duration,
    and per-function maximum concurrent executions.
  - **C. SQS** — visible messages and oldest-message age for `orders_queue` and the three
    DLQs, plus DLQ visible depth. **Caveat:** oldest-message age covers messages waiting in
    SQS only; it does **not** detect a `queued` DynamoDB order whose outbox event never
    reached SQS or a `PENDING` outbox record. Use the stuck-order procedure below for those.
  - **D. DynamoDB** — throttled requests and system errors for `orders`, `inventory`,
    `idempotency`, and `outbox`.
  - **E. Stream processing** — `IteratorAge` for the outbox stream (`outbox_publisher`) and
    orders stream (`notify`).
  - **F. Business metrics** — `OrdersSubmitted`, `OrdersConfirmed`,
    `OrderRejections` split by `Outcome` (`out_of_stock`/`price_changed`),
    `IdempotencyConflicts`, `DuplicateOrderReplays`, and `PendingOutboxEvents`.
    `OrderRejections` are expected business outcomes, not infrastructure errors.
    `PendingOutboxEvents` is populated only by `scripts/check_stuck_orders.py
    --publish-metrics`; it has no data until that script runs.
  - **G. Stuck-order checks** — `StuckQueuedOrders` and `StuckPendingOutboxEvents` from the
    same script; also empty until it runs with `--publish-metrics`.
- Business metrics use CloudWatch EMF (namespace `FlashRush/Business`), only the
  `Environment` and optional `Outcome` dimensions, and never contain customer/order
  identifiers as dimensions. EMF extraction is at-least-once, so treat counts as operational
  signals, not billing-grade totals.
- The access-log 429 filter is dashboard visibility only (there is no dedicated 429 alarm);
  it depends on the API Gateway access-log JSON `status` field and counts only requests that
  reach the access-log stage.

## Alarm: `dlq-not-empty`

**Meaning**: at least one order failed processing `sqs_max_receive_count` times (default 3)
and was moved to `orders-dlq`. The order was NOT lost — it's sitting in the DLQ.

**Investigate:**
1. `aws sqs receive-message --queue-url <orders-dlq-url> --max-number-of-messages 10`
2. Read the message body — it's the exact same JSON `process_order` failed on. Check
   CloudWatch Logs for that `order_id`/`correlation_id` (structured JSON logs make this a
   direct filter, see `docs/observability.md`) to see the actual exception.
3. Common causes: a genuine bug in `process_order` (fix, deploy, then replay — see below), a
   malformed message that should have been caught by `validate_order` but wasn't (fix the
   validation gap too, not just this one message), or a transient DynamoDB issue (check
   DynamoDB CloudWatch metrics for throttling).

**Replay** (after the root cause is fixed and deployed):
```bash
# Move each DLQ message back onto the main queue, then delete it from the DLQ.
aws sqs receive-message --queue-url <orders-dlq-url> --max-number-of-messages 10 --attribute-names All
# For each message:
aws sqs send-message --queue-url <orders-queue-url> --message-body '<body from above>'
aws sqs delete-message --queue-url <orders-dlq-url> --receipt-handle '<handle from above>'
```
There is no automated replay script for `orders-dlq` in this repo — DLQ messages represent
failures that deserve a human look before blindly resubmitting, per the investigate step
above.

## Alarm: `process-order-errors`

**Meaning**: `process_order` is erroring at a rate that could indicate a systemic problem
(before individual messages have necessarily exhausted `maxReceiveCount` and hit the DLQ).

**Investigate**: CloudWatch Logs for `process_order`, filtered to `level: "ERROR"` in the
relevant time window. Check for a common `correlation_id` pattern (one bad batch) vs. spread
across many orders (systemic — check DynamoDB health, IAM permission changes, a bad deploy).

## Alarm: `validate-order-4xx-rate`

**Meaning**: a high rate of `400` responses — usually a client-side integration bug (a caller
sending malformed requests), not a system failure. Check API Gateway access logs
(`docs/observability.md`) for the request bodies causing rejections; the `errors` array in
each `400` response names the exact validation failure.

## Alarm: `api-gateway-5xx`

**Meaning**: API Gateway is returning 5xx responses over the threshold
(`api_5xx_alarm_threshold`, default 5 per 5-minute period) — usually backend Lambda errors,
integration failures, or timeouts. This is distinct from the existing 4xx alarm.

**Investigate**:
1. Use dashboard section A to see whether 5xx aligns with Lambda errors/timeouts or a
   specific route; check API Gateway access logs (`requestId`, `routeKey`, `status`,
   `integrationErrorMessage`) around the alarm window.
2. Check the invoked Lambda's CloudWatch Logs and errors/duration metrics. Look for a recent
   deploy, permission change, throttling, or downstream dependency failure.
3. Confirm whether requests were rejected before reaching the order pipeline or whether
   orders were accepted and later retried; use `correlation_id`/`order_id` in structured logs
   to trace affected orders. Fix the root cause before replaying any failed orders.

## Alarm: `process-order-throttles`

**Meaning**: the `process_order` Lambda had throttled invocations over the threshold
(`lambda_throttles_alarm_threshold`, default 1 per 5-minute period). Invocations were
rejected by concurrency limits, delaying order processing and potentially growing the
`orders_queue` backlog. Messages are not lost: SQS retries them, but prolonged throttling
can lead to visibility timeouts and eventually DLQ movement.

**Investigate**:
1. Check dashboard section B for `process_order` throttles, concurrent executions, and
   errors, and section C for `orders_queue` visible messages/oldest-message age.
2. Check account-level Lambda concurrency quota, any reserved concurrency configuration, and
   whether another function or traffic spike is consuming the shared pool. Compare with
   `orders_queue` age and the `orders-queue-oldest-message-age` alarm.
3. Check `process_order` logs for throttled batches/retries and dashboard section A/C to see
   whether the API is also affected. Reduce load or raise concurrency limits/reserved
   concurrency only after reviewing account quotas and cost; verify the queue drains and
   `orders_dlq` remains empty.

## Alarm: `orders-queue-oldest-message-age`

**Meaning**: the oldest message in `orders_queue` has been waiting longer than
`orders_queue_age_alarm_seconds` (default 300 seconds). Messages may still be in the queue
rather than the DLQ; this catches a backlog before redrive exhaustion.

**Investigate**:
1. Check dashboard section C for queue depth/age and section B for `process_order`
   errors/throttles/concurrency; section E for stream lag if the backlog originated upstream.
2. **Do not stop here:** SQS `ApproximateAgeOfOldestMessage` only measures messages in the
   queue. It does **not** detect orders left `queued` in DynamoDB whose outbox event never
   reached SQS, nor `PENDING` outbox records. Run the stuck-order check below.
3. Check `orders_dlq` and the `dlq_not_empty` alarm; if messages are exhausting retries,
   follow the `dlq-not-empty` procedure. If `process_order` is erroring or throttled, follow
   the corresponding alarm procedure. Confirm the backlog drains after remediation; avoid
   deleting messages without investigation.

## Alarm: `orders-table-throttles`

**Meaning**: the `orders` DynamoDB table is returning throttled requests over the threshold
(`dynamodb_throttles_alarm_threshold`, default 1 per 5-minute period). Reads/writes may be
delayed or failing, affecting order placement, status reads, and processing.

**Investigate**:
1. Check dashboard section D for `ThrottledRequests` and `SystemErrors` across all four
   tables; confirm whether throttling is isolated to `orders`, which operation, and whether
   a traffic spike or hot partition is involved.
2. Check `process_order`/`place_order` logs and Lambda errors for DynamoDB
   throttling/retry symptoms; check dashboard section A/C for API errors or queue backlog.
3. Review table capacity mode/settings, partition key distribution (`order_id`), request
   bursts, and recent traffic changes. After mitigation, verify throttling stops and any
   queued or dead-lettered failed operations are recovered through the relevant runbook
   steps.

## Alarms: outbox publisher (`outbox-publisher-errors`, `outbox-publisher-throttles`, `outbox-publisher-iterator-age`, `outbox-publisher-dlq-not-empty`)

**Meaning**: the transactional outbox publisher is failing, throttled, falling behind on the
outbox stream, or has exhausted retries/record age and delivered a record to
`outbox-publisher-dlq`. An outbox record left `PENDING` means the order exists but its SQS
handoff has not completed.

**Investigate**:
1. Check `outbox_publisher` CloudWatch Logs for the exception and `order_id`/`correlation_id`.
2. For `outbox-publisher-dlq-not-empty`, read the queue message metadata (Lambda on-failure
   records contain invocation/stream metadata, not the full outbox payload).
3. Scan the outbox table for `PENDING` records and inspect their age, or run
   `scripts/check_stuck_orders.py` (below).
4. After fixing the root cause, use the dry-run-first replay tool:
   `python scripts/replay_outbox.py` then `python scripts/replay_outbox.py --execute`.
   Replay is at-least-once and may create duplicate SQS messages, so the Phase 5 consumer's
   idempotency must remain intact. See ADR-004 for details.

## Alarms: notification delivery (`notify-errors`, `notify-iterator-age`, `notification-dlq-not-empty`)

**Meaning**: `notify` failed to process one or more DynamoDB Stream records (malformed record
or SNS publish failure), is behind on the `orders` stream (`IteratorAge` over 60 seconds), or
a failed record was delivered to `notification-dlq` after retry attempts/record age were
exhausted. The handler returns the failed record's DynamoDB `SequenceNumber` as its batch
checkpoint so earlier successful publishes are preserved and Lambda retries from that record.

**Investigate**:
1. Check `notify` CloudWatch Logs for the error and the reported `SequenceNumber`; use
   `correlation_id`/`order_id` from the order record to trace the affected order. Logs are
   where identifiers are correlated; the alarm message itself contains no customer PII.
2. Inspect `notification-dlq` messages. On-failure destination records contain Lambda
   invocation/stream metadata (not the original order payload), so use the sequence range
   and logs to identify the affected order(s). Confirm the current order item in DynamoDB
   (status, confirmed timestamp) and whether a confirmation notification was already
   published for it.
3. Fix the root cause (SNS permissions/topic issue, malformed stream event, code bug) before
   replaying. There is no automated notification replay script in this repository.
4. Recover affected confirmation(s) through a controlled manual procedure using the stored
   confirmed order, and delete/mark the DLQ message only after verifying recovery. Delivery is
   **at-least-once**: a retry or manual recovery can produce a duplicate notification, so
   downstream consumers must deduplicate by `order_id` (the first confirmed notification is
   authoritative). Never claim exactly-once delivery.

## Stuck-order detection and response

Use `scripts/check_stuck_orders.py` to look for states SQS queue age cannot see. It scans the
`orders` table for old `queued` orders, the `outbox` table for old `PENDING` records, and
reports `orders_dlq` depth (visible, not-visible, and delayed counts). It is read-only by
default:

```bash
python scripts/check_stuck_orders.py \
  --project-name <project_name> \
  --environment <environment> \
  --region <region>
```

Defaults: thresholds of 900 seconds for `queued` orders and 300 seconds for `PENDING`
outbox records; table/DLQ names derived from `${project_name}-${environment}`. Override
with `--queued-age-seconds`, `--outbox-age-seconds`, `--orders-table-name`,
`--outbox-table-name`, or `--orders-dlq-url` as needed.

The JSON report includes counts, thresholds, `has_findings`, and bounded samples (order/outbox
IDs and ages) for investigation; it never includes payloads or customer fields. Published
metrics contain only counts and the `Environment` dimension.

- **Old `queued` orders**: inspect each sampled order in DynamoDB and its outbox record.
  Check structured logs by `order_id`/`correlation_id` for processing/outbox errors. If the
  outbox record is still `PENDING`, fix the outbox publisher issue and replay it with
  `scripts/replay_outbox.py` (dry run first). If the outbox event was published, trace its
  SQS message and check whether it is in flight, exhausted to DLQ, or failed validation.
- **Old `PENDING` outbox records**: follow the outbox publisher alarm procedure above, fix
  the stream/publisher problem, then replay with `scripts/replay_outbox.py` (dry run first,
  then `--execute`). Replays are at-least-once and rely on consumer idempotency.
- **`processing_dlq` JSON field depth > 0** (the script reads the `orders_dlq` queue but
  retains the legacy key name `processing_dlq` in its report): follow the `dlq-not-empty`
  procedure above; depth includes in-flight/delayed messages that the visible-message alarm
  may not see.

**Periodic monitoring proposal (not created by Terraform):** run this script on a schedule
in the deployed account, for example from an EventBridge Scheduler target or an operations
cron job with a least-privilege role (DynamoDB `Scan` on the `orders`/`outbox` tables, SQS
`GetQueueAttributes` on `orders_dlq`, and CloudWatch `PutMetricData` if publishing). Use
`--publish-metrics` to populate dashboard `PendingOutboxEvents` (namespace
`FlashRush/Business`) and `StuckQueuedOrders`/`StuckPendingOutboxEvents` (namespace
`FlashRush/Operational`), and/or `--fail-on-findings` so the scheduled job exits `1` on
findings. Without an external schedule, dashboard sections F (`PendingOutboxEvents`) and G
have no data. `ApproximateAgeOfOldestMessage` remains a queue-only signal; do not treat it
as complete stuck-order detection.

## Deployment rollback

Standard Lambda rollback: re-deploy the previous `source_code_hash` (Terraform tracks this —
`terraform apply` against a reverted commit redeploys the prior version). No blue/green or
canary deployment is configured for this project — see `docs/limitations.md`.
