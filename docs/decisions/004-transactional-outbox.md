# ADR-004: Transactional Outbox for flash-sale order intake

## Status
Accepted

## Context
Flash-sale order intake (`POST /sales/{sale_id}/orders`) must atomically:

- create the order with server-calculated pricing;
- consume the client's `Idempotency-Key` exactly once;
- record an event for asynchronous downstream processing; and
- guard against an inventory price changing between the time it was read and
  the time the order is accepted.

Writing to DynamoDB and then sending to SQS as two separate calls would be a
dual write: either call can fail after the other succeeds, producing an order
with no queued message or a queued message with no order. A read-before-write
idempotency check alone also has a race window when two identical requests
arrive concurrently.

## Decision

### Transactional Outbox
`src/handlers/place_order.py` writes the order, idempotency record, and an
outbox event in a single DynamoDB `TransactWriteItems` transaction:

| Table | Operation | Condition |
|---|---|---|
| `orders` | Put order (`status = queued`) | `attribute_not_exists(order_id)` |
| `idempotency` | Put idempotency record (`sale_id`, derived `idempotency_key`, `client_idempotency_key`, `owner_subject`, `order_id`, `request_hash`, `created_at`, `expires_at`) | `attribute_not_exists(idempotency_key)` |
| `outbox` | Put `ORDER_QUEUED` event (`outbox_id`, `order_id`, `sale_id`, `event_type`, `payload`, `status = PENDING`, `created_at`) | `attribute_not_exists(outbox_id)` |
| `inventory` | ConditionCheck each requested SKU | `attribute_exists(sku) AND unit_price = :expected_unit_price` |

All operations commit or none do. The handler never calls SQS. The Phase 4
outbox publisher (below) reads `PENDING` outbox records and delivers them to
the standard SQS queue. The full downstream processing payload is stored in
the outbox `payload` attribute as a JSON string, with every monetary value
(`unit_price`, `line_total`, `total`) serialized as an exact fixed-point
string so no binary floating-point precision is lost.

### Outbox Publisher (Phase 4)
`src/handlers/outbox_publisher.py` is a DynamoDB Streams-triggered Lambda on
the outbox table's stream. It is the only component that sends outbox events
to SQS:

- Processes stream records in order and handles only `INSERT` events.
  `MODIFY` and `REMOVE` events are ignored, including the publisher's own
  `PENDING -> PUBLISHED` update so it does not self-trigger.
- Deserializes `NewImage`, extracts `outbox_id`, and performs a strongly
  consistent `GetItem` on the outbox table.
- If the current record's `status` is `PUBLISHED`, the record is skipped.
- If `status` is `PENDING`, the stored `payload` is validated as a JSON object
  string and sent verbatim via SQS `SendMessage` to the existing
  `orders_queue`. Monetary values are never reconstructed from floating-point
  numbers: the exact stored fixed-point strings, `order_id`, `sale_id`,
  `customer_id`, items, `correlation_id`, and other request/event metadata are
  preserved byte-for-byte from the outbox record. The publisher never calls
  SNS.
- After SQS accepts the message, a conditional `UpdateItem` changes `status`
  from `PENDING` to `PUBLISHED` and sets `published_at` and `updated_at`
  (condition: `status = PENDING`). If the condition fails because another
  invocation already marked the record `PUBLISHED`, that is treated as
  success. Other state changes or errors fail the record for retry; nothing is
  marked `PUBLISHED` before SQS accepts the message.

#### Delivery semantics: at-least-once
Delivery is **at-least-once**, not exactly-once. If SQS accepts a message but
the subsequent DynamoDB update fails (or the process stops between the two
calls), the outbox record remains `PENDING` and a retry publishes the same
payload again. Two concurrent invocations can also both read `PENDING` and
send before either conditional update succeeds. Duplicate SQS messages are
therefore possible even though successful records are marked `PUBLISHED` and
skipped on later stream deliveries.

The Phase 5 downstream consumer (`src/handlers/process_order.py`) processes
flash-sale messages from `orders_queue` idempotently: a `TransactWriteItems`
call conditionally decrements `available`, increments `reserved`, verifies
the stored `unit_price`, and transitions the pre-created order from `queued`
to `confirmed`; already-finalized orders are successful no-ops. Duplicate
handling does not rely on the publisher alone.

#### Partial batch failure handling
The event source mapping enables `ReportBatchItemFailures`
(`FunctionResponseTypes`). The handler processes records in order, stops at
the first failed record, and returns:

```json
{"batchItemFailures": [{"itemIdentifier": "<DynamoDB SequenceNumber>"}]}
```

using the record's DynamoDB `SequenceNumber` (never its `eventID`). Records
already processed earlier in the batch remain `PUBLISHED` and are skipped when
the batch is retried; records after the failed one are retried from that
checkpoint. Malformed or unsupported records raise and are reported for retry
(or fail the invocation if no `SequenceNumber` is available) rather than
being silently discarded.

#### Event source mapping and failure destination
The outbox event source mapping is configured with:

| Setting | Value |
|---|---|
| Source | outbox DynamoDB stream ARN |
| Starting position | `TRIM_HORIZON` |
| Batch size | 10 |
| Function response types | `ReportBatchItemFailures` |
| Maximum retry attempts | 5 |
| Maximum record age | 3600 seconds |
| Bisect batch on function error | enabled |
| On-failure destination | existing `outbox_publisher_dlq` SQS queue |

When retries are exhausted, the record is too old, or batch processing fails,
Lambda sends an on-failure record to `outbox_publisher_dlq` containing
invocation/stream metadata (`requestContext`, `responseContext`,
`DDBStreamBatchInfo`, and similar fields) — not the outbox payload itself.
The execution role is granted `sqs:SendMessage` on both `orders_queue` and
`outbox_publisher_dlq` because Lambda delivers the on-failure record using
that role.

#### Publisher IAM
The separate `outbox_publisher` role grants only:

- `dynamodb:GetItem`, `dynamodb:UpdateItem` on the outbox table;
- `dynamodb:DescribeStream`, `dynamodb:GetRecords`,
  `dynamodb:GetShardIterator`, `dynamodb:ListStreams` on the outbox table's
  stream;
- `sqs:SendMessage` on `orders_queue` and `outbox_publisher_dlq`;
- its own CloudWatch Logs and X-Ray permissions.

It is not granted `dynamodb:TransactWriteItems`, SNS, or any permission on the
orders, inventory, or idempotency tables.

#### Monitoring and manual recovery
CloudWatch alarms cover publisher Lambda errors, throttles, `IteratorAge`,
and visible messages in `outbox_publisher_dlq`, all publishing to the
dedicated operational alert topic (`order-operations-alerts`) described in
ADR-006 — never the customer notification topic.

`scripts/replay_outbox.py` recovers `PENDING` records left behind by
publisher failures:

- It scans the outbox table for `PENDING` records, applies a configurable age
  threshold (`--min-age-seconds`, default 300), and defaults to dry-run mode
  that only reports counts, identifiers, and ages.
- Passing `--execute` publishes each eligible record's original stored
  payload using the same validated publisher path and marks the record
  `PUBLISHED` only after SQS accepts the message.
- Per-record errors are reported without deleting or modifying the pending
  record; the tool exits non-zero if any record fails. Output avoids printing
  payload contents.
- Replay is also at-least-once and may create duplicate SQS messages (for
  example if a message was already delivered but its status update failed);
  recovery therefore depends on the Phase 5 consumer being idempotent.

### Atomic order creation
The order record contains `order_id`, `sale_id`, `customer_id` (the verified
JWT subject, per ADR-005), `owner_subject` (the same verified subject),
`items` (with `sku`, `quantity`, `unit_price`, and `line_total`), the
server-calculated `total`, `correlation_id`, `request_hash`, derived
`idempotency_key`, `status = queued`, `created_at`, and `updated_at`.
`order_id` is generated server-side; client-supplied `customer_id`, `order_id`,
`unit_price`, and `total` fields are rejected with HTTP 400 by
`validate_flash_order`. The verified customer identity always comes from
`requestContext.authorizer.jwt.claims.sub`, never from the request body or
arbitrary headers.

### Order status API (Phase 6, secured in Phase 8.1)
`src/handlers/order_status.py` implements the read-only customer tracking
endpoint `GET /orders/{order_id}` through an API Gateway HTTP API v2
`AWS_PROXY` integration. The route requires a JWT with the `orders:read` scope
(ADR-005). The handler extracts the verified subject from
`requestContext.authorizer.jwt.claims.sub`; missing or malformed verified claims
return HTTP 401 `unauthorized`. It accepts only `GET` (other methods return
HTTP 405 `method_not_allowed`), extracts the identifier from
`pathParameters.order_id` or falls back to parsing `rawPath`, rejects missing,
blank, control-character, slash-containing, or oversized identifiers with
HTTP 400, and returns HTTP 404 `order_not_found` for an unknown order, a
non-owned order, or a legacy order lacking `owner_subject`. Those three cases
are deliberately indistinguishable to callers.

#### Read consistency
The handler calls DynamoDB `GetItem` on the orders table with
`ConsistentRead=True` for the exact `order_id` key. It never serves cached or
eventually consistent data and every response, including errors, sets
`Cache-Control: no-store` so intermediaries do not cache order state.

#### Supported statuses
Only the statuses currently written by the existing processors are accepted
from storage:

| Status | Meaning |
|---|---|
| `queued` | Flash order accepted, awaiting inventory reservation/confirmation |
| `confirmed` | Legacy order written as confirmed, or flash order inventory reserved and confirmed |
| `rejected_out_of_stock` | Terminal flash rejection: inventory row missing or insufficient available stock |
| `rejected_price_changed` | Terminal flash rejection: inventory unit price no longer matches the order price |

An unknown or missing stored status, a missing/mismatched stored `order_id`,
or an invalid stored optional field (including a `failure_reason` other than
`out_of_stock` or `price_changed`) is treated as a malformed record and returns
HTTP 500 `internal_error` without exposing stored contents.

#### Response contract
A successful HTTP 200 response is a JSON object containing only this
allowlist:

| Field | Presence |
|---|---|
| `order_id` | Always |
| `sale_id` | Only when stored (flash orders; legacy orders omit it) |
| `status` | Always, one of the four statuses above |
| `created_at` | When stored (legacy and flash orders currently store it) |
| `updated_at` | When stored (flash orders; legacy confirmed orders omit it) |
| `confirmed_at` | Only when stored (supported if present; Phase 5 currently updates `updated_at` instead of writing this field) |
| `rejected_at` | Only when stored (supported if present; Phase 5 currently updates `updated_at` instead of writing this field) |
| `failure_reason` | Only when stored (`out_of_stock` or `price_changed` for rejected orders) |

Timestamps are stored as DynamoDB numbers (returned as `Decimal` by boto3)
and serialized as JSON integers for whole non-negative Unix epoch seconds, so
`Decimal` values never reach `json.dumps` and no binary float precision loss
occurs. Optional fields are never assumed to exist. Error responses are
`{"errors": [...]}` for HTTP 400, `{"error": "order_not_found"}` for HTTP 404,
`{"error": "method_not_allowed"}` (with an `Allow: GET` header) for HTTP 405,
`{"error": "internal_error"}` for HTTP 500, and
`{"error": "service_unavailable"}` for HTTP 503 on DynamoDB or AWS client
failures. Internal exception messages, stack traces, and AWS error details are
never included in responses. Expected DynamoDB/AWS client failures are logged
server-side as a generic error message with correlation/order identifiers only;
unexpected failures log a server-side traceback with the same identifiers for
diagnosis.

#### Privacy considerations
The response is built by explicit field allowlisting; it never returns
`customer_id`, `owner_subject`, `correlation_id`, `idempotency_key`,
`request_hash`, `items`, `total`, the complete outbox payload, or internal AWS
error details. Request logs use only correlation/order identifiers, and
malformed stored records return a generic error rather than echoing stored
data. Verified identities, JWTs, Authorization headers, and raw claims are
never logged.

#### Authentication, ownership, and IAM
The route requires a JWT authorizer with the `orders:read` scope (ADR-005).
`get_order_status` compares the verified subject to the order's stored
`owner_subject`; only an exact match returns the allowlisted view. Unknown,
non-owned, and legacy-unowned orders all return the same `404
{"error":"order_not_found"}` response. Legacy orders created before Phase 8.1
have no `owner_subject` and are not publicly retrievable. Native HTTP API route
throttling is configured at the stage (`api_throttle_rate_limit` /
`api_throttle_burst_limit`); AWS WAF cannot be attached directly to HTTP API
and remains a documented limitation (ADR-005, `docs/security.md`).

The `order_status` Lambda runs on Python 3.12 with handler
`handlers.order_status.lambda_handler`, `ORDERS_TABLE_NAME`, active X-Ray
tracing, and its own CloudWatch log group. Its dedicated least-privilege IAM
role grants only `dynamodb:GetItem` on the exact orders table ARN, its own
CloudWatch Logs permissions, and X-Ray trace permissions — no DynamoDB write
permissions and no changes to unrelated roles.

### Idempotency (customer-scoped in Phase 8.1)
`Idempotency-Key` is required (case-insensitive header lookup; missing/blank
returns HTTP 400). Before pricing, the handler derives the customer-scoped
DynamoDB range key with `place_order.derive_idempotency_key`: `v1:<sha256>` of
the canonical JSON tuple `(sale_id, owner_subject, client_idempotency_key)`,
and performs a strongly consistent `GetItem` on the idempotency table keyed by
`(sale_id, derived_idempotency_key)`. This keeps the partition key `sale_id`
and prevents two customers using the same client `Idempotency-Key` from
colliding or replaying each other's orders. Records store
`client_idempotency_key` and `owner_subject`, and replay/conflict handling
checks the stored `owner_subject`. `request_hash` is computed
deterministically with `common.pricing.request_hash` over the normalized
request (`sale_id`, verified subject, and items sorted by SKU), so JSON key
ordering and item ordering do not change the digest while a different
subject, item, quantity, or sale does.

- Same key + same hash: look up `order_id` on the idempotency record,
  strongly consistently read that order from the orders table, and return the
  stored status with the existing `order_id`, the replay request's
  `correlation_id`, and `duplicate: true` (HTTP 200) without creating new
  orders, idempotency records, or outbox events. If the referenced order is
  missing or lacks a status, the handler treats this as an internal
  consistency error and returns HTTP 500 `order_consistency_error` rather
  than silently returning a stale status.
- Unsupported extra fields (top level or item level) are rejected with
  HTTP 400 by `validate_flash_order`, so two requests under the same key can
  never be treated as duplicates solely because ignored fields differed.
- Same key + different hash: HTTP 409 `idempotency_conflict`.
- No record: proceed to pricing and the conditional transaction. The Put
  condition on the idempotency record closes the read-before-write race. If
  the transaction is cancelled because that condition failed, the handler
  re-reads the idempotency record consistently and returns either the existing
  order (duplicate) or a 409 conflict.
- `expires_at` is set to `created_at + 24h`; DynamoDB TTL deletion is
  best-effort, so an existing record is always treated as authoritative
  until DynamoDB actually removes it.

### Server-side pricing
The client submits only `items` (`sku`, `quantity`); the customer identity is
the verified JWT subject and a body `customer_id` is rejected.
Authoritative unit prices are loaded from the inventory table with strongly
consistent `GetItem` reads via `handlers.inventory.get_unit_prices` and
priced with `common.pricing.price_order` using `Decimal` arithmetic
(`ROUND_HALF_UP` to two decimal places). Each inventory item is then
ConditionChecked in the transaction against the exact price that was read.

If a price changed or the SKU disappeared between the read and the
transaction, DynamoDB cancels the whole transaction and returns
`TransactionCanceledException` with the failing inventory condition indexes.
No order, idempotency record, or outbox event is written; the handler returns
HTTP 409 `inventory_price_changed` with the affected SKUs, and the client can
retry under the same idempotency key with fresh prices. Unknown sales/SKUs
return HTTP 404 `inventory_not_found` before any write.

### IAM
Because DynamoDB authorizes transactional `Put` entries through `PutItem` and
`ConditionCheck` entries through `ConditionCheckItem`, the `place_order` role
grants only:

- `dynamodb:GetItem`, `dynamodb:PutItem` on the orders table;
- `dynamodb:GetItem`, `dynamodb:PutItem` on the idempotency table;
- `dynamodb:GetItem`, `dynamodb:ConditionCheckItem` on the inventory table;
- `dynamodb:PutItem` on the outbox table;
- its own CloudWatch Logs and X-Ray permissions.

It is not granted `dynamodb:TransactWriteItems` (not a separate IAM action
required by AWS) and is not granted any SQS permission.

### Failure and retry considerations
- **Atomicity:** every write and price check is in one transaction, so a
  cancellation due to a price change, duplicate idempotency key, or
  conditional failure leaves no partial records.
- **Concurrent identical requests:** the transaction serializes the idempotency
  Put; the loser re-reads the idempotency record and returns the winner's order
  as a duplicate. Concurrent requests with the same key but different payloads
  yield HTTP 409.
- **Transaction conflicts:** cancellation reasons not attributable to an
  inventory condition failure are retried a bounded number of times
  (`MAX_TRANSACTION_ATTEMPTS = 3`) with fresh server-generated IDs; if still
  cancelled, the handler returns HTTP 409 `transaction_conflict` instead of
  an unhandled error. DynamoDB transaction cancellation guarantees no write
  occurred, so retrying is safe.
- **Retry after failure:** a failed transaction does not create an idempotency
  record, so the client can retry with the same `Idempotency-Key` and a fresh
  request; a successful retry creates exactly one order and outbox event.
- **Downstream delivery:** because the outbox event commits with the order,
  the Phase 4 publisher delivers it to SQS at-least-once. Duplicates are
  possible on retry after an SQS success/DynamoDB update failure or from
  concurrent invocations, so the Phase 5 consumer must be idempotent.
- **Order notifications:** the `notify` Lambda publishes an "Order confirmed"
  SNS notification for legacy `INSERT` events whose stored status is
  `confirmed` and for `MODIFY` transitions from `queued` to `confirmed` when
  the Phase 5 consumer confirms a flash order. Inserts with `queued`,
  `rejected_out_of_stock`, `rejected_price_changed`, or any other
  non-confirmed status are ignored, as are unrelated `MODIFY` transitions,
  updates to already-confirmed orders, and rejected orders. This preserves
  legacy confirmed-order notifications without premature alerts for flash
  orders. Notification delivery remains at-least-once. `place_order` itself
  never calls SNS or SQS. Notification partial-batch failure handling,
  retries/on-failure DLQ, and operational alert separation are covered in
  ADR-006.

## Alternatives considered
- **DynamoDB write followed by `sqs.send_message`.** Rejected: dual write with
  failure windows between the two calls.
- **Read-before-write idempotency check only.** Rejected: two concurrent
  requests can both observe no record and both create orders.
- **DynamoDB Streams on `orders` as the event source.** Rejected for this
  phase in favor of an explicit outbox record so the payload and `PENDING`
  status are durable before asynchronous delivery and can be operated/retried
  independently.
- **Storing monetary values as JSON numbers.** Rejected: JSON numbers risk
  float precision loss in downstream consumers; fixed-point strings preserve
  exact Decimal values.
- **Auto-repricing on an inventory price change.** Rejected: the client sees
  a clear 409 and can decide whether to retry at the new authoritative price.

## Consequences
- Order intake never calls SQS, and no SQS IAM permission is needed for
  `place_order`.
- Duplicate requests return the existing order's actual stored status with
  `duplicate: true` and do not create extra orders, idempotency records, or
  outbox events.
- Tests cover successful intake, server-side Decimal pricing, injected price
  rejection, unknown SKU/sale, missing idempotency key, duplicate replay,
  conflicting payload, concurrent idempotency race, price-change rollback,
  outbox contents, absence of SQS calls, API responses, verified JWT subject
  handling, customer-scoped idempotency keys, and legacy `POST /orders`
  handler regression (`tests/integration/test_place_order.py`).
- The outbox publisher delivers at-least-once with partial-batch failure
  reporting and an on-failure DLQ. The Phase 5 `process_order` consumer
  reserves inventory atomically, rejects out-of-stock or price-changed orders
  terminally, and records confirmation/rejection transitions; it is covered by
  `tests/integration/test_process_order_flash.py` and
  `tests/integration/test_notify.py`. Publisher behavior and recovery tooling
  are covered by `tests/integration/test_outbox_publisher.py` and
  `tests/unit/test_replay_outbox.py`.
