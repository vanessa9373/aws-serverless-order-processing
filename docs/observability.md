# Monitoring and Observability

Nothing described here has been deployed to AWS (`docs/deployment.md`). Structured logs,
handlers, business-metric emission, and the stuck-order script are tested locally/against
moto; Terraform resources and wiring are validated statically. Live CloudWatch dashboard
rendering, EMF metric extraction, access-log metric filtering, alarm evaluation, and
SNS/email delivery have not been observed in a deployed account.

## Implemented

### Structured logs, correlation IDs, and tracing

- **Structured JSON logs** (`src/common/logging_utils.py`) — every log line is a single JSON
  object with `timestamp`, `level`, `message`, and (when available) `correlation_id` and
  `order_id`. CloudWatch Logs Insights can filter one order's entire trail across the API
  and pipeline Lambdas with a single `correlation_id` query.
- **Correlation IDs**: API handlers (`validate_order`, `place_order`, `order_status`)
  accept a bounded safe `x-correlation-id` header (`[A-Za-z0-9._:-]{1,128}`) or generate a
  UUID when it is missing or invalid. `place_order` persists it on the order/idempotency
  records and in the outbox event; `outbox_publisher` → SQS → `process_order` → DynamoDB
  Streams → `notify` preserve the trail. Legacy `validate_order` threads it through the SQS
  message body to `process_order` and `notify`.
- **X-Ray tracing** enabled (`tracing_config { mode = "Active" }`) on all eight Lambda
  functions — `validate_order`, `process_order`, `notify`, `inventory`,
  `inventory_admin`, `place_order`, `outbox_publisher`, and `order_status` — in
  `infrastructure/terraform/lambda.tf`. Each execution role grants
  `xray:PutTraceSegments` and `xray:PutTelemetryRecords` (`iam.tf`, pinned by
  `tests/unit/test_terraform_security.py`), so end-to-end traces work across the legacy
  pipeline and the flash order/outbox/status paths once deployed.
- **API Gateway access logs** with correlation-relevant fields (`requestId`, `routeKey`,
  `status`, `responseLength`, `integrationErrorMessage`). The declared format contains no
  customer or order identifiers.

### Per-environment CloudWatch dashboard (Phase 8.3)

`infrastructure/terraform/cloudwatch_dashboard.tf` defines one
`aws_cloudwatch_dashboard.flashrush` per Terraform environment:

- Name: `${project_name}-${environment}-flashrush`, exposed as the
  `cloudwatch_dashboard_name` output. The `Environment` dimension on every custom metric
  query is `var.environment`, so environments do not mix business/limited custom metrics.
- It references only resources already defined in this Terraform configuration and adds
  no public resources or log-query widgets (so rendering it does not run Logs Insights
  queries).
- Widget sections:
  - **A. API Gateway** — request `Count`, `4xx`, `5xx`, `Latency` Average and P95, and 429
    responses from the access-log metric filter described below.
  - **B. Lambda** — all eight functions (`validate_order`, `process_order`, `notify`,
    `inventory`, `inventory_admin`, `place_order`, `outbox_publisher`, `order_status`) for
    `Invocations`, `Errors`, `Throttles`, `Duration` (average), and `ConcurrentExecutions`
    (maximum, per function).
  - **C. SQS** — all four queues (`orders_queue`, `orders_dlq`,
    `outbox_publisher_dlq`, `notification_dlq`) for visible messages and oldest-message
    age, plus visible-message depth for the three DLQs. A caveat widget states that SQS age
    only covers queued messages and does **not** detect queued DynamoDB orders whose outbox
    event never reached SQS or `PENDING` outbox records.
  - **D. DynamoDB** — all four tables (`orders`, `inventory`, `idempotency`, `outbox`) for
    `ThrottledRequests` and `SystemErrors`.
  - **E. Stream processing** — `IteratorAge` for the outbox stream (`outbox_publisher`)
    and the orders stream (`notify`).
  - **F. Business metrics** — `OrdersSubmitted`, `OrdersConfirmed`, `OrderRejections`
    split by `Outcome` (`out_of_stock`, `price_changed`), `IdempotencyConflicts`,
    `DuplicateOrderReplays`, and `PendingOutboxEvents`.
  - **G. Stuck-order checks** — `StuckQueuedOrders` and `StuckPendingOutboxEvents` from
    `scripts/check_stuck_orders.py`, plus text explaining that these have no data until the
    script runs with `--publish-metrics` and that SQS age is not a complete stuck-order
    check.
- The dashboard and its metric dimensions are pinned by static assertions in
  `tests/unit/test_terraform_observability.py`.

### EMF business metrics (Phase 8.3)

`src/common/metrics.py` provides `emit_business_metric()`, which writes a single-line
CloudWatch Embedded Metric Format (EMF) JSON event to stdout. Lambda forwards stdout to
CloudWatch Logs, where CloudWatch extracts the metric into the `FlashRush/Business`
namespace without a new IAM permission (the Lambda roles already have log-write access).
`ENVIRONMENT` and `METRICS_NAMESPACE` are set only on `place_order` and `process_order`;
they default to `dev` and `FlashRush/Business` in local/direct invocations.

| Metric | Emitted by | Emission condition | Dimensions |
|---|---|---|---|
| `OrdersSubmitted` | `place_order` | New order accepted with HTTP `202` | `Environment` |
| `DuplicateOrderReplays` | `place_order` | Same-key idempotent replay with HTTP `200` | `Environment` |
| `IdempotencyConflicts` | `place_order` | Same key with different payload, HTTP `409` | `Environment` |
| `OrdersConfirmed` | `process_order` | Newly confirmed order (flash transition to `confirmed` or legacy newly created order); already-finalized/duplicate no-ops emit nothing | `Environment` |
| `OrderRejections` | `process_order` | Newly recorded terminal flash rejection | `Environment`, `Outcome` (`out_of_stock` or `price_changed`) |
| `PendingOutboxEvents` | `scripts/check_stuck_orders.py --publish-metrics` | Count of `PENDING` outbox records seen during a script run | `Environment` |

Rules enforced by the helper and tests:

- Only `Environment` and the optional bounded `Outcome` (`out_of_stock`,
  `price_changed`) are dimensions. Outcomes are restricted to the fixed allowlist
  (`ALLOWED_OUTCOMES`); metric names and units are validated against bounded identifier
  patterns, and non-finite or non-numeric values are rejected.
- Order IDs, sale IDs, customer subjects/IDs, correlation IDs, email addresses, phone
  numbers, addresses, and payloads are never emitted as dimensions or EMF properties.
- Expected business rejections (`OrderRejections`) are counted separately from Lambda
  `Errors`/infrastructure alarms. Retryable processing failures and failed validations do
  not emit business outcome metrics.
- EMF extraction is at-least-once, so metric values can occasionally duplicate and are
  best-effort business signals, not billing-grade accounting. Metrics also require traffic
  and EMF ingestion before they appear; the dashboard shows no series until then.

### API Gateway 429 metric filter (Phase 8.3)

API Gateway HTTP APIs do not publish a separate native 429/throttle count metric here.
`aws_cloudwatch_log_metric_filter.api_gateway_429` in `cloudwatch_dashboard.tf` runs on the
existing `aws_cloudwatch_log_group.api_gateway` log group with pattern
`{ $.status = "429" }`. It publishes `ApiGateway429Count` (`Count`, value `1`) into the
`FlashRush/Operational` namespace with only the `Environment = var.environment` dimension.

The pattern matches the declared JSON access-log format in `api_gateway.tf`, where
`status = "$context.status"` produces a JSON string field such as `"status":"429"`.
`tests/unit/test_terraform_observability.py` validates the pattern against a sample event
matching that format (and a non-matching `"status":"200"` event) and asserts that neither
the filter dimensions nor the access-log format contains customer identifiers.

Limitations: the count only covers requests that reach the access-log stage; there is no
data until a 429 is logged; it depends on the access-log format retaining a `status` field;
it is a custom CloudWatch metric with a small cost; it is dashboard visibility only (no
dedicated 429 alarm is configured); and it has been validated statically against a sample
event, not against live API Gateway logs.

### Dedicated operational alert topic and alarms

- **Dedicated operational alert topic** (`infrastructure/terraform/sns.tf`):
  `aws_sns_topic.order_operations_alerts`
  (`${project_name}-${environment}-order-operations-alerts`, KMS `alias/aws/sns`) is
  separate from the customer-facing `order_notifications` topic. Every CloudWatch alarm
  publishes **only** to this operational topic; customer confirmation notifications remain
  only on `order_notifications`, with their existing JSON payload preserved.
- **CloudWatch alarms** (`infrastructure/terraform/cloudwatch.tf`) — all 14 publish only to
  `order_operations_alerts`, with unique metric definitions and no duplicate coverage:
  - Existing 10 (preserved): `dlq_not_empty` (`orders_dlq` visible messages),
    `process_order_errors` (`process_order` `Errors`), `validate_order_4xx` (API Gateway
    `4xx`), `outbox_publisher_errors`, `outbox_publisher_throttles`,
    `outbox_publisher_iterator_age`, `outbox_publisher_dlq_not_empty`,
    `notify_errors`, `notify_iterator_age`, and `notification_dlq_not_empty`.
  - Added 4 (genuinely missing coverage):
    - `api_gateway_5xx` — `AWS/ApiGateway` `5xx` sum over 5 minutes, greater than
      `api_5xx_alarm_threshold` (default `5`). Complements the existing `4xx` alarm.
    - `process_order_throttles` — `AWS/Lambda` `Throttles` for `process_order`, sum over
      5 minutes, greater than or equal to `lambda_throttles_alarm_threshold` (default
      `1`). Complements the existing outbox-publisher throttle alarm.
    - `orders_queue_oldest_message_age` — `AWS/SQS` `ApproximateAgeOfOldestMessage` on
      `orders_queue`, maximum over 5 minutes, greater than
      `orders_queue_age_alarm_seconds` (default `300`). Complements DLQ depth and errors
      by catching a growing backlog before messages are dead-lettered.
    - `orders_table_throttles` — `AWS/DynamoDB` `ThrottledRequests` on the `orders` table,
      sum over 5 minutes, greater than or equal to `dynamodb_throttles_alarm_threshold`
      (default `1`). Other tables are visible on the dashboard.
  - All four new thresholds are validated positive numeric Terraform variables. New alarms
    use `treat_missing_data = "notBreaching"` and the same operational topic.
- Alarm names, descriptions, dimensions, and SNS alarm messages contain only CloudWatch
  resource/metric metadata and remediation guidance — no customer PII (names, email
  addresses, phone numbers, addresses, or customer identifiers). Notification failures are
  investigated in `notify` CloudWatch Logs using `correlation_id`/`order_id`, not by putting
  customer data into alarm messages.
- **Optional operations email subscription** (`aws_sns_topic_subscription.ops_email`):
  only created when `alarm_notification_email` is non-empty after trimming whitespace.
  With the default `""` no subscription exists: alarms still publish to the SNS topic, but
  there is no email recipient and no claim that an operator receives an email. When an
  address is configured, AWS sends a subscription-confirmation email; alerts are delivered
  only after the recipient clicks the confirmation link. Terraform cannot confirm it, so
  an unconfirmed subscription is not proof of alert delivery.

### Stuck-order detection (Phase 8.3)

`SQS ApproximateAgeOfOldestMessage` only measures messages waiting in the queue. It does
**not** detect a DynamoDB order left `queued` because its outbox event never reached SQS,
nor a `PENDING` outbox record that was never published. The dashboard, alarms, and this
documentation state that limitation explicitly; SQS age is never claimed to detect every
stuck order.

`scripts/check_stuck_orders.py` is a read-only-by-default operational script covering
three states:

1. **Old `queued` orders** in the `orders` table — scans `status = "queued"` with
   `ProjectionExpression = "order_id, created_at"` and reports orders older than
   `--queued-age-seconds` (default `900`).
2. **Old `PENDING` outbox records** in the `outbox` table — scans `status = "PENDING"`
   with `ProjectionExpression = "outbox_id, order_id, created_at"` and reports records
   older than `--outbox-age-seconds` (default `300`).
3. **`orders_dlq` depth** — reads `ApproximateNumberOfMessages`,
   `ApproximateNumberOfMessagesNotVisible`, and `ApproximateNumberOfMessagesDelayed` via
   SQS `GetQueueAttributes`, reporting visible/not-visible/delayed/total counts. The
   existing `dlq_not_empty` alarm already pages on visible messages; the script provides a
   point-in-time stuck-order view including in-flight/delayed counts.

The script prints a JSON report with environment, `checked_at`, thresholds, counts, bounded
samples (up to 20) containing IDs/ages for investigation, and `has_findings`. It never
reads or prints outbox payloads or customer fields. It resolves default names
`${project_name}-${environment}-orders`, `${project_name}-${environment}-outbox`, and
`${project_name}-${environment}-orders-dlq`; table name and DLQ URL overrides are
available as flags.

- `--publish-metrics` additionally publishes count-only metrics with only the
  `Environment` dimension: `PendingOutboxEvents` (all `PENDING` outbox records seen) to
  `FlashRush/Business`, and `StuckQueuedOrders` (stale queued orders) and
  `StuckPendingOutboxEvents` (stale pending outbox records) to
  `FlashRush/Operational`. No order/outbox IDs or customer data are published.
- `--fail-on-findings` returns exit code `1` when any stale queued order, stale pending
  outbox record, or `orders_dlq` message depth exists; useful for a scheduled job.

No Terraform scheduler, IAM role, or alarm is created for this script. To monitor
periodically in a deployed account, schedule it externally (for example an EventBridge
Scheduler target or a CI/operations cron job) with credentials limited to DynamoDB scan on
the two tables, `sqs:GetQueueAttributes` on `orders_dlq`, and
`cloudwatch:PutMetricData` when using `--publish-metrics`; use `--fail-on-findings` or
alert on the published metrics. Until it runs with `--publish-metrics`, dashboard sections
F (`PendingOutboxEvents`) and G have no data. See `docs/operations-runbook.md` for the
investigation procedure.

## Not implemented

- No PagerDuty/Opsgenie/Slack subscriber or automated paging integration for the
  operational alert topic. Email is optional and manually confirmed; a production
  deployment must confirm a subscription or add another subscriber if human alert delivery
  is required.
- No automated `notification_dlq` replay script/tooling; notification failure recovery is a
  manual runbook procedure (see `docs/operations-runbook.md`).
- No Terraform-managed scheduler or IAM role for `scripts/check_stuck_orders.py`, and no
  automatic stuck-order alarm or remediation. The script is run on demand or scheduled
  externally; see the limitations above and `docs/limitations.md`.
- No live AWS deployment verification of dashboards, EMF extraction, metric filters,
  alarms, or stuck-order scans; all verification is static Terraform tests, unit tests, and
  moto/local harness tests.
