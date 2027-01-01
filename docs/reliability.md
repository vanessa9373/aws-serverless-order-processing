# Reliability and Disaster Recovery

## Failure handling implemented (verified, not just designed)

- **Retry + DLQ**: `sqs_max_receive_count = 3` by default (Terraform variable), verified against
  a `maxReceiveCount = 2` test configuration in
  `tests/integration/test_pipeline.py::test_processing_failure_triggers_retry_then_dlq` — a
  message that always fails is redelivered exactly `maxReceiveCount` times, then moved to the
  DLQ, never lost.
- **Partial batch failure isolation** (ADR-002): one bad order in a 10-message batch doesn't
  force redelivery of the other 9.
- **Idempotent processing** (ADR-001): redelivery (from retries, from DLQ replay, from a
  client's own retry) never creates a duplicate order record.
- **Notification failure handling** (ADR-006): `notify` processes DynamoDB stream records in
  order and reports partial-batch failures using each failed record's DynamoDB
  `SequenceNumber` as `batchItemFailures[].itemIdentifier` (never `eventID`). Processing stops
  at the first failure, so notifications already published earlier in the batch stay
  checkpointed and are not republished by the retry. Malformed records are reported for retry
  when a sequence number exists; a failure without a sequence number fails the invocation
  rather than being silently discarded. Irrelevant events/transitions are ignored without
  failure and do not initialize the SNS client.
- **Notification retry and on-failure DLQ** (ADR-006): the `notify` DynamoDB Streams event
  source mapping uses `ReportBatchItemFailures`, `maximum_retry_attempts = 5`,
  `maximum_record_age_in_seconds = 3600`, and `bisect_batch_on_function_error = true`.
  Exhausted/expired records are sent to the standard, SSE-SQS-encrypted `notification_dlq`
  (14-day retention). `tests/integration/test_notify.py` verifies retry from the failed
  checkpoint and preservation of earlier successful publishes against moto-mocked SNS; the
  managed AWS event-source-mapping redrive/on-failure delivery itself is configured and
  statically validated, not live-AWS verified.
- **At-least-once notifications, never exactly-once**: DynamoDB Streams redelivery, Lambda
  retries, and SNS delivery can all duplicate a notification. Downstream consumers must
  deduplicate by `order_id` (for example, treating the first confirmed notification for an
  order as authoritative and ignoring repeats). The system makes no exactly-once claim.
- **DLQ alarms**: `dlq_not_empty`, `outbox_publisher_dlq_not_empty`, and
  `notification_dlq_not_empty` fire when messages are visible in their respective DLQs —
  operations finds out promptly instead of a DLQ silently accumulating. All alarms publish
  only to the dedicated `order-operations-alerts` SNS topic, never the customer
  notification topic.

## Observability and stuck-order detection (Phase 8.3)

- A per-environment CloudWatch dashboard (`cloudwatch_dashboard_name` output) visualizes
  API Gateway count/latency/4xx/5xx/429, all eight Lambdas (invocations, errors, throttles,
  duration, concurrent executions), all four SQS queues' visible messages/oldest-message age
  plus DLQ depth, all four DynamoDB tables' throttles/system errors, stream `IteratorAge` for
  the outbox and orders streams, EMF business metrics, and stuck-order script metrics.
- All 14 CloudWatch alarms (the 10 existing plus API Gateway 5xx, `process_order` throttles,
  `orders_queue` oldest-message age, and `orders` table throttles) publish only to the
  dedicated `order-operations-alerts` topic. The four new thresholds are configurable
  Terraform variables; no duplicate alarm coverage was added.
- Business metrics are best-effort EMF counts with bounded `Environment` and optional
  `Outcome` dimensions only; expected order rejections are tracked separately from Lambda
  errors. `PendingOutboxEvents` and the stuck-order metrics are populated only when
  `scripts/check_stuck_orders.py --publish-metrics` runs.
- SQS `ApproximateAgeOfOldestMessage` only observes messages waiting in the queue. It does
  not detect orders left `queued` in DynamoDB whose outbox event never reached SQS or
  `PENDING` outbox records. `scripts/check_stuck_orders.py` covers those states and
  `orders_dlq` depth; there is no Terraform scheduler or automatic remediation, so periodic
  detection requires an external schedule/runbook process. EMF/metric-filter/dashboard/alarm
  and stuck-order-script behavior is static/moto verified only, not live-AWS verified.

## Operational alerting

- All CloudWatch alarms publish only to the separate
  `${project_name}-${environment}-order-operations-alerts` SNS topic. Operational alarm
  messages contain only CloudWatch resource/metric metadata — no customer PII.
- `alarm_notification_email` is optional and defaults to `""`. With no value (or only
  whitespace), Terraform creates no email subscription: alarms publish to the SNS topic but
  no email is delivered. If an address is configured, AWS requires the recipient to confirm
  the subscription via the email AWS sends before alerts reach the mailbox. Terraform cannot
  confirm it; an unconfirmed subscription is not alert delivery.

## Failure replay procedure

See [`docs/operations-runbook.md`](./operations-runbook.md) for the step-by-step DLQ replay
process, including manual investigation/recovery for the notification DLQ. There is no
automated notification replay script in this repository; `scripts/replay_outbox.py` covers
PENDING outbox records.

## What's a single point of failure today, and why that's an accepted trade-off

- **Single region.** No cross-region replication for SQS, DynamoDB, or SNS. This project is
  scoped to demonstrate the processing pipeline's correctness, not multi-region DR — that's a
  distinct, larger topic covered by a separate flagship project (`aws-warm-standby-dr`) rather
  than duplicated here.
- **No API Gateway custom domain / WAF.** Native HTTP API route throttling is configured,
  but AWS WAF cannot be attached directly to an API Gateway HTTP API; CloudFront+WAF or a
  REST API would be needed for WAF-managed protections. Out of scope for this project.
- **No default paging recipient.** Operational alarms are isolated on their own SNS topic,
  but no email subscriber exists by default and no paging service is integrated. Confirm an
  email subscription or attach another subscriber before relying on human alert delivery.

## What would need to be true before calling this production-ready

- A real DLQ replay drill against a deployed environment (this repo has never been deployed —
  see `docs/deployment.md`), not just the moto-verified redrive mechanics, plus live
  verification of Lambda's DynamoDB Streams retry/on-failure delivery to `notification_dlq`
  and SNS/email subscription confirmation.
- Load testing at realistic production volume. The existing tools — `scripts/load_test.py`
  (legacy in-process micro-benchmark) and the local Moto harness + Locust scenarios
  (`scripts/local_api_server.py`, `loadtests/locustfile.py`) — are local-only and do not
  measure AWS capacity (see `docs/load-testing.md` and `docs/limitations.md`).
- A production Cognito OAuth callback URL (not the localhost development default) and a
  WAF strategy (CloudFront+WAF or REST API) — see `docs/security.md`.
- A confirmed operational alert recipient (or pager integration) and a reviewed notification
  DLQ replay procedure for real incidents.
