# Requirements

## Business problem

FlashRush is a serverless flash-sale order-processing system. During a sale, order intake must
accept requests without losing committed orders, survive client retries and message redelivery
without double-processing, reserve limited inventory atomically without overselling, and give
operations a clear signal (and a place to look) when an order genuinely cannot be processed.

The repository also retains the original internal `validate_order`/`process_order` path for
regression coverage. The unauthenticated legacy `POST /orders` route was removed and is not a
live API requirement.

## Intended users

- Customers / client applications using Cognito-authenticated FlashRush API routes.
- Operations/on-call, using the dedicated operational SNS topic, CloudWatch alarms/dashboard,
  the dedicated DLQs, and the read-only stuck-order scan
  (see [`docs/operations-runbook.md`](./operations-runbook.md)).

## Business goals

- Accept valid flash-sale orders quickly (`202` queued) and expose terminal outcomes through
  owner-only status reads.
- Audit every live API route with Cognito JWT authentication and route-specific scopes.
- Never create a duplicate logical order from a retried submission with the same customer,
  sale, and `Idempotency-Key`; allow independent customers to reuse the same key safely.
- Never oversell: reserve inventory atomically with the order confirmation, and classify
  out-of-stock and changed-price outcomes as terminal rejections rather than infrastructure
  failures.
- Isolate genuinely failing orders/events so they do not block others, and surface exhausted
  failures in DLQs and alarms instead of dropping them.
- Notify downstream systems when an order is confirmed, with honest at-least-once delivery
  semantics and partial-batch checkpointing.

## Functional requirements

### Live API and order intake

1. `POST /sales/{sale_id}/orders` requires a Cognito JWT with scope
   `flashrush-api/orders:write` plus `Idempotency-Key`. The handler validates the flash-order
   body (rejecting client-supplied identity, prices, totals, order IDs, and unsupported
   fields), derives customer identity only from the verified JWT `sub`, and looks up prices
   server-side.
2. Idempotency is scoped to `(sale_id, owner_subject, client_idempotency_key)` using a
   deterministic `v1:<sha256>` key. A replay with the same payload returns `200` and the
   existing order; reuse with a different payload returns `409` without creating another
   order. Idempotency records carry a 24-hour TTL.
3. A new order is committed with one DynamoDB `TransactWriteItems`: order (`queued`),
   idempotency record, outbox event (`PENDING`), and an inventory `ConditionCheck` per unique
   SKU (existence/price). Ambiguous conditional-write conflicts are retried up to three
   attempts; the API returns `202` only after the transaction commits.
4. `GET /orders/{order_id}` requires scope `flashrush-api/orders:read` and returns an
   allowlisted status only when the verified JWT `sub` equals the stored `owner_subject`.
   Unknown, non-owned, and legacy unowned orders return the identical `404`. Reads are strongly
   consistent and responses are non-cacheable.
5. `GET /sales/{sale_id}/inventory` requires scope `flashrush-api/inventory:read` and is
   read-only. Inventory creation is a separate direct-invocation-only `inventory_admin`
   Lambda with no API route or API Gateway invoke permission; existing stock cannot be reset.

### Processing, inventory, and outbox

6. The transactional outbox is delivered by a DynamoDB Streams-triggered `outbox_publisher`:
   it reads the outbox row consistently, sends the order event to the standard encrypted SQS
   `orders_queue`, and conditionally marks the row `PUBLISHED`. Stream events are processed
   at-least-once; irrelevant stream record types are ignored.
7. `process_order` consumes SQS batches with `ReportBatchItemFailures` and uses a single
   DynamoDB transaction to reserve inventory (`available -= qty`, `reserved += qty`, with
   stock and price conditions) and move the order from `queued` to `confirmed`.
8. If the transaction condition fails, `process_order` strongly reads the failing inventory
   rows and writes a terminal `rejected_out_of_stock` or `rejected_price_changed` status.
   Already-finalized/duplicate deliveries are idempotent no-ops. Retryable failures continue
   through SQS redelivery and, after `sqs_max_receive_count` (default 3), `orders_dlq`.
9. An order's terminal states are `confirmed`, `rejected_out_of_stock`, and
   `rejected_price_changed`; malformed/retryable failures must not be silently marked terminal.

### Notifications and operational alerting

10. `notify` consumes the `orders` DynamoDB Stream and publishes only confirmed-order
    notifications to the customer `order-notifications` SNS topic. Irrelevant events and
    transitions are ignored without initializing an SNS client.
11. Notification failures use DynamoDB `SequenceNumber` partial-batch checkpoints, stop at the
    first failure, retry up to 5 attempts or 1 hour (with batch bisect), and dead-letter
    exhausted/expired records to the encrypted `notification_dlq`. Delivery is at-least-once,
    never exactly-once; consumers must deduplicate by `order_id`.
12. All CloudWatch alarms publish only to the dedicated encrypted
    `order-operations-alerts` SNS topic, separate from customer notifications, with no
    customer PII in alarm messages. `alarm_notification_email` is optional; empty creates no
    subscription, and a configured email requires manual AWS subscription confirmation.

### Legacy internal path

13. `validate_order` and the legacy `process_order` path remain internally for regression
    coverage only and are not reachable from API Gateway. Legacy order total validation
    checks `sum(quantity * unit_price)` against the submitted `total` within a $0.01
    tolerance; tax, shipping, and discounts are not modeled.

## Nonfunctional requirements

- **Correlation IDs** threaded from the initial HTTP request through every log line across
  the Lambda handlers, with client-supplied values bounded to a safe character set.
- **Security and least privilege**: every live API route requires Cognito JWT + scope;
  one dedicated IAM role per Lambda grants only actions/resources that function uses; bodies,
  arbitrary headers, and unverified JWT payloads are never trusted as identity; no secrets in
  the repository. Least privilege is verified by construction and static tests, not live IAM
  policy simulation.
- **Encryption at rest**: SQS SSE-SQS (including DLQs), DynamoDB AWS-owned encryption, SNS
  `alias/aws/sns`; DynamoDB PITR enabled. Customer-managed KMS keys, VPC/NAT, and WAF are
  deliberate deferrals documented in `docs/security.md` and `docs/limitations.md`.
- **Observability**: one per-environment CloudWatch dashboard covers API Gateway, all eight
  Lambdas, all four SQS queues/DLQs, all four DynamoDB tables, both stream iterator ages, and
  business metrics. EMF business metrics use only bounded `Environment` and optional bounded
  `Outcome` dimensions with no customer/order/sale identifiers. All 14 operational alarms
  route only to the operational topic. The single access-log 429 metric filter is
  dashboard-only and documented as such.
- **Stuck-order detection**: `scripts/check_stuck_orders.py` scans old `queued` orders, old
  `PENDING` outbox rows, and `orders_dlq` depth (reported in its JSON under the legacy
  `processing_dlq` key), read-only by default with optional count-only metrics. Terraform
  creates no scheduler and SQS oldest-message age is not claimed to detect every stuck state.
- **Local-only load testing**: the Moto harness + Locust scenarios in `docs/load-testing.md`
  demonstrate local correctness and DB invariants only; they are not AWS capacity or
  throughput measurements.
- **Cost transparency**: `docs/cost-analysis.md` documents list-price estimates for a clearly
  marked proposed `ap-south-1` assumption, excludes Free Tier, and states all usage
  assumptions.

## Assumptions and constraints

- **Never deployed to AWS.** Verification is offline: moto-mocked/local harness tests,
  Terraform `fmt`/`init -backend=false`/`validate`, Checkov, Ruff, packaging smoke test, and
  dependency audit. No `terraform plan`, `apply`, or `destroy` has been run. See
  [`docs/deployment.md`](./deployment.md) and [`docs/limitations.md`](./limitations.md).
- All live API routes require Cognito JWT authentication with route-specific scopes
  (`docs/security.md`, ADR-005); the unauthenticated `POST /orders` route is removed.
- AWS WAF cannot be attached directly to an API Gateway HTTP API; native route throttling is
  configured instead. CloudFront+WAF or REST API is proposed future work, not implemented.
- Terraform's default region is `us-east-1`; the cost model's `ap-south-1` assumption is
  proposed for planning and requires confirmation.
