# Architecture

## Live FlashRush pipeline

```text
Client (Cognito access token with route scope)
  │  HTTPS + Authorization: Bearer <JWT>
  ▼
API Gateway HTTP API ($default stage, access logs, route throttling)
  ├─ POST /sales/{sale_id}/orders    [scope flashrush-api/orders:write] ──▶ place_order Lambda
  │      │  single TransactWriteItems (up to 3 conflict retries)
  │      ├─▶ orders table       Put status=queued
  │      ├─▶ idempotency table  Put v1:<sha256(sale_id, owner_subject, client_key)>
  │      ├─▶ outbox table       Put status=PENDING, event ORDER_QUEUED
  │      └─▶ inventory table    ConditionCheck unit_price/attribute_exists per SKU
  │             │
  │             └─ DynamoDB Streams (outbox NEW_IMAGE) ──▶ outbox_publisher Lambda
  │                                                        │ strongly consistent GetItem
  │                                                        ├─▶ SQS SendMessage orders_queue
  │                                                        └─▶ outbox Update PENDING→PUBLISHED
  │                                                              │ (on-failure/retries)
  │                                                              ▼
  │                                                        outbox_publisher_dlq
  │
  ├─ GET /orders/{order_id}           [scope flashrush-api/orders:read]  ──▶ order_status Lambda
  │      strongly consistent GetItem; owner_subject must equal verified JWT sub (else same 404)
  │
  └─ GET /sales/{sale_id}/inventory   [scope flashrush-api/inventory:read] ──▶ inventory Lambda
         read-only Query by sale_id

SQS orders_queue (standard, SSE-SQS, batch 10, 5s window, ReportBatchItemFailures)
  ──▶ process_order Lambda
        ├─ flash message: single TransactWriteItems
        │    ├─ inventory Update per SKU: available -= qty, reserved += qty
        │    │    conditions: available >= qty AND unit_price matches order price
        │    └─ orders Update status queued→confirmed
        │  transaction canceled by condition:
        │    strongly consistent inventory reads classify terminal
        │    rejected_out_of_stock / rejected_price_changed; conditional order update
        │  already-finalized duplicate: idempotent no-op
        ├─ retryable failure: ProcessingFailure → batchItemFailures → SQS redelivery
        │    after sqs_max_receive_count (Terraform default 3) ──▶ orders_dlq
        └─ orders table MODIFY/INSERT stream records (NEW_AND_OLD_IMAGES)
               └─▶ notify Lambda
                     ├─ confirmed INSERT or queued→confirmed MODIFY ──▶ SNS order-notifications
                     ├─ irrelevant events/transitions ignored (no SNS client created)
                     └─ failure: partial-batch checkpoint by SequenceNumber, stops at first
                          failure; retry up to 5 attempts / 3600s / bisect; exhausted or
                          expired records ──▶ notification_dlq
```

`inventory_admin` is a direct-invocation-only Lambda (no API route, no API Gateway invoke
permission) used to create sale inventory. The legacy public `POST /orders` route was removed
in Phase 8.1; `validate_order` and the legacy `process_order` path remain internally for
regression coverage only and are not exposed through API Gateway.

**Terraform:** `infrastructure/terraform/{sqs,dynamodb,sns,lambda,api_gateway,auth,iam,cloudwatch,cloudwatch_dashboard}.tf`.
**Code:** `src/handlers/{place_order,outbox_publisher,process_order,notify,order_status,inventory,inventory_admin,validate_order}.py`;
shared auth/metrics/pricing/schema/logging/config in `src/common/`.

## Sequence: a new FlashRush order

```mermaid
sequenceDiagram
    participant C as Client (Cognito JWT)
    participant API as API Gateway HTTP API
    participant PO as place_order
    participant D as DynamoDB (orders/idempotency/outbox/inventory)
    participant S as DynamoDB Streams
    participant OP as outbox_publisher
    participant Q as SQS orders_queue
    participant P as process_order
    participant N as notify
    participant SNS as SNS order-notifications

    C->>API: POST /sales/{sale_id}/orders + Idempotency-Key
    API->>API: JWT signature/issuer/audience/scope orders:write
    API->>PO: invoke with verified JWT claims
    PO->>D: strongly consistent idempotency lookup
    alt existing same payload
        PO->>D: strongly consistent order lookup
        D-->>PO: order
        PO-->>C: 200 duplicate replay (no new order)
    else existing different payload
        PO-->>C: 409 conflict
    else new request
        PO->>D: strongly consistent GetItem unit_price per unique SKU
        PO->>D: TransactWriteItems: put order(queued) + idempotency + outbox(PENDING) + ConditionCheck inventory unit_price
        Note over PO,D: On conditional idempotency conflict, retries up to 3 ambiguous attempts; BotoCoreError returns 503 without fresh retry loop
        D-->>PO: committed
        PO-->>C: 202 accepted (queued)
        D->>S: outbox INSERT stream record
        S->>OP: invoke
        OP->>D: strongly consistent outbox GetItem
        OP->>Q: SendMessage ORDER_QUEUED
        OP->>D: conditional Update outbox PENDING→PUBLISHED
        Q->>P: batch deliver (ReportBatchItemFailures)
        P->>D: TransactWriteItems inventory reserve + order queued→confirmed OR terminal rejection
        Note over P,D: Already-terminal duplicate = no-op; retryable failure returns batchItemFailures
        D->>S: orders INSERT/MODIFY stream records
        S->>N: invoke
        alt confirmed
            N->>SNS: publish confirmed notification
        else queued INSERT or rejected transition
            N->>N: ignore
        end
    end
```

Additional API paths:

- `GET /orders/{order_id}` (`orders:read`) calls `order_status`, which performs a strongly
  consistent GetItem and returns only an allowlisted response when the verified JWT `sub`
  equals the stored `owner_subject`; unknown, non-owned, and legacy unowned orders all get the
  identical `404`.
- `GET /sales/{sale_id}/inventory` (`inventory:read`) calls the read-only `inventory` Lambda,
  which Queries by `sale_id`; it never exposes a write operation.

## Failure and retry paths

```mermaid
sequenceDiagram
    participant Q as SQS orders_queue
    participant P as process_order
    participant DLQ as SQS orders_dlq

    Q->>P: deliver batch (attempt 1)
    P->>P: retryable failure raises ProcessingFailure
    P-->>Q: batchItemFailures (failed message not deleted)
    Note over Q: visibility timeout (120s default) expires
    Q->>P: redeliver (attempt 2, then 3)
    P-->>Q: batchItemFailures while failures persist
    Note over Q: maxReceiveCount exceeded (Terraform default 3)
    Q->>DLQ: moved automatically by SQS RedrivePolicy
    Note over DLQ: CloudWatch dlq_not_empty alarm fires (> 0 visible)
```

- **Orders queue:** `sqs_max_receive_count` defaults to **3** in `variables.tf`/`sqs.tf`
  (the moto integration test uses a `maxReceiveCount = 2` test configuration to verify redrive
  semantics quickly).
- **DynamoDB Streams mappings (`notify` and `outbox_publisher`):** `ReportBatchItemFailures`,
  batch size 10, max retry attempts 5, max record age 3600 seconds, bisect on function error,
  and an `on_failure` destination SQS DLQ (`notification_dlq` / `outbox_publisher_dlq`).
  Checkpoints use DynamoDB `SequenceNumber`. Stream records are processed in order and at
  least once; `notify` stops at the first failure so earlier successes remain checkpointed.
- **Operator visibility:** all 14 CloudWatch alarms publish only to the dedicated
  `order-operations-alerts` SNS topic. Customer notifications stay on `order-notifications`.
- **Order status / reconciliation:** terminal flash statuses are `confirmed`,
  `rejected_out_of_stock`, and `rejected_price_changed`. `scripts/check_stuck_orders.py`
  covers old `queued` orders, old `PENDING` outbox rows, and `orders_dlq` depth; it is not
  scheduled by Terraform and does not repair anything.

## Trust boundary

```mermaid
flowchart TB
    subgraph Public
      Client[API client / customer]
    end
    subgraph "AWS account (proposed ap-south-1 deployment; never applied)"
      Cognito[Cognito user pool + resource server scopes]
      APIGW[API Gateway HTTP API - JWT authorizer on all three routes]
      subgraph "Least-privilege IAM per Lambda"
        PO[place_order]
        OS[order_status]
        INV[inventory read-only]
        ADM[inventory_admin direct invoke only]
        OP[outbox_publisher]
        P[process_order]
        N[notify]
        V[validate_order legacy internal only]
      end
      Orders[(DynamoDB orders + streams)]
      Inv[(DynamoDB inventory)]
      Idem[(DynamoDB idempotency)]
      Outbox[(DynamoDB outbox + streams)]
      Q[(SQS orders_queue)]
      DLQs[(orders_dlq, outbox_publisher_dlq, notification_dlq)]
      Topic[(SNS order-notifications - customer)]
      OpsTopic[(SNS order-operations-alerts - ops)]
      CW[CloudWatch dashboard, 14 alarms, EMF metrics, access-log 429 filter]
    end
    Client -->|HTTPS + Cognito JWT| APIGW
    Client -->|token issuance| Cognito
    APIGW --> PO --> Orders
    APIGW --> PO --> Idem
    APIGW --> PO --> Outbox
    APIGW --> PO --> Inv
    APIGW --> OS --> Orders
    APIGW --> INV --> Inv
    Outbox -->|Streams| OP --> Q --> P
    P --> Orders
    P --> Inv
    P -->|retryable failure| DLQs
    Orders -->|Streams| N --> Topic
    N -.->|on-failure| DLQs
    OP -.->|on-failure| DLQs
    CW -->|alarms only| OpsTopic
    OpsTopic -.->|optional, manually confirmed email| OpsEmail[Operations mailbox]
    CW -.->|reads metrics/logs| Q
    CW -.->|reads metrics/logs| Orders
    CW -.->|reads metrics/logs| Outbox
    CW -.->|reads metrics/logs| APIGW
```

- Public entry points are only the three JWT-protected API routes (plus Cognito token
  issuance). `inventory_admin` has no API route or API Gateway invoke permission.
- Handlers derive customer identity only from the API Gateway-verified
  `requestContext.authorizer.jwt.claims.sub`; body/header customer IDs are rejected or
  ignored. `place_order` scopes idempotency keys by `(sale_id, owner_subject, client_key)`.
- Queue/topic/table encryption uses service-managed keys (SSE-SQS, DynamoDB AWS-owned
  encryption, SNS `alias/aws/sns`); no customer-managed KMS keys exist. VPC/NAT, WAF, and
  custom domains are not provisioned.
- Alarm names, descriptions, dimensions, and SNS alarm bodies contain only CloudWatch
  metadata, not customer PII. The optional ops email receives no email until the subscription
  is manually confirmed.

## Managed vs. custom

| Concern | Choice | Why |
|---|---|---|
| Queueing + retry/DLQ | SQS (managed) | Redrive-to-DLQ and at-least-once delivery are managed; `ReportBatchItemFailures` isolates bad messages |
| Flash order intake | Custom DynamoDB transaction + transactional outbox | Atomically records order, customer-scoped idempotency, outbox event, and price checks without dual-writing SQS — see ADR-004 |
| Idempotency | Custom (DynamoDB conditional writes) | Business-specific identity: customer/sale/client key, request hash, and order linkage — see ADR-001/ADR-004 |
| Inventory reservation | Custom DynamoDB transaction | Atomic reservation with price check and terminal rejection classification; avoids oversell — see ADR-004 |
| Event-driven fan-out | DynamoDB Streams + SNS (managed) | Standard AWS pattern for change-triggered notifications and outbox delivery |
| Batch failure isolation | Custom (`batchItemFailures` / `SequenceNumber` checkpoints) | Application decides which failures are retryable — see ADR-002/ADR-006 |
| API layer | API Gateway HTTP API (managed) | Lower request pricing than REST API for this project's scope; HTTP API feature set is sufficient. HTTP APIs do not support direct WAF attachment or REST usage plans/API keys — verify current regional pricing before relying on a specific percentage saving |
| Authentication | Cognito user pool + API Gateway JWT authorizer | Verified JWT signature/issuer/audience/scope before Lambda invocation; owner checks enforced in handlers — see ADR-005 |
| Operational alerts | Separate SNS topic + CloudWatch alarms | Customer notifications and operational alarms never share a topic; ops email optional/manual — see ADR-006 |
| Stuck-order detection | Local script + external scheduling (not Terraform) | SQS oldest-message age alone cannot see DynamoDB-queued orders or `PENDING` outbox rows; Terraform creates no scheduler |

## Implementation status

**Implemented and locally tested (moto/local harness/unit):**

- Cognito/JWT route authorizer configuration is statically validated; local harness emulates
  JWT claims and verifies handler subject/ownership behavior. Customer-scoped idempotency,
  owner-only order status, read/admin inventory separation, transactional order intake,
  outbox delivery and duplicate/no-op behavior, atomic inventory reservation, terminal
  rejections, notification filtering/partial failures, SNS topic separation, EMF metrics,
  and stuck-order script logic.
- Local Moto-harness Locust scenarios and DB verification (local only; not AWS capacity).

**Statically validated (Terraform fmt/validate/Checkov + static tests):**

- Resource wiring, IAM least-privilege policies, API routes/scopes, removed legacy route,
  event source mappings, DLQs, alarms/dashboard, metric filter pattern, optional ops email
  guard, and packaging zip-root/import shape.

**Not tested against live AWS:**

- `terraform apply`/rollback, Cognito token issuance and API Gateway JWT enforcement, IAM
  enforcement, Lambda packaging/invocation in Lambda, managed SQS redrive, DynamoDB Streams
  retry/on-failure delivery to DLQs, SNS delivery/email confirmation, live EMF extraction,
  dashboard rendering, alarm evaluation, stuck-order scans against real tables, and AWS
  quotas/cost/latency/throughput.

**Proposed future work (not implemented):**

- A deployed load test against real AWS; CloudFront+WAF or REST API WAF strategy; production
  HTTPS Cognito callback; confirmed paging/on-call subscriber; automated notification DLQ
  replay; managed scheduling/alerting for the stuck-order script; budgets/billing alarms;
  customer notification subscribers; and live verification of all managed integrations.
