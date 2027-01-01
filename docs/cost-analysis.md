# Cost Analysis

**Status:** independent planning estimate for the Terraform in this repository.
**This stack has never been deployed to AWS.** No AWS resource was created to obtain
these numbers; no `terraform plan`, `apply`, or `destroy` was run.

- **Pricing checked:** 2026-12-31 (USD, list prices).
- **Proposed region assumption:** `ap-south-1` (Asia Pacific / Mumbai), **pending
  confirmation**. Terraform's `aws_region` variable defaults to `us-east-1`; this
  estimate uses `ap-south-1` as a proposed deployment region for planning.
  Re-check every rate if a different region is chosen.
- **Free Tier:** **excluded.** Every estimate charges list prices from the first
  unit, even where AWS offers a Free Tier allowance (for example Lambda requests,
  SQS requests, DynamoDB storage, CloudWatch logs/metrics/dashboards/alarms, SNS
  requests, Cognito MAUs, X-Ray traces, and data transfer). This is deliberately
  conservative: actual bills may be lower if an account qualifies for Free Tier
  allowances, and AWS pricing and allowances can change.
- **Taxes, Support plans, and AWS Credits are excluded.**
- **Scope:** one environment (`dev` by default) in one region. There are no
  multi-region resources, VPC/NAT Gateways, customer-managed KMS keys, WAF, or
  managed schedulers in the application Terraform. Current Terraform state uses
  local state; no remote S3 state bucket exists or has been applied (the separate
  bootstrap configuration is offline-validated only and excluded from scenario
  totals).

This document replaces the earlier unverified `$7–19/month` estimate. That estimate
assumed different pricing assumptions (including Free Tier allowances and a
`us-east-1` price table) and omitted several currently billable resources; it should
not be used.

## What Terraform provisions (billing inventory)

| Area | Resources actually defined in `infrastructure/terraform/` | Billing behavior |
|---|---|---|
| API | One API Gateway HTTP API with `$default` stage, access logs, and route throttling | Per request + access-log ingestion/storage |
| Compute | Eight Lambda functions (`validate_order`, `process_order`, `notify`, `inventory`, `inventory_admin`, `place_order`, `outbox_publisher`, `order_status`), Python 3.12, x86_64, 256 MB, Active X-Ray tracing, reserved concurrency 20/20/10/20/5/20/10/20 | Per invocation + GB-second; no provisioned concurrency |
| Event sources | Three Lambda event source mappings: SQS orders queue → `process_order`; orders DynamoDB stream → `notify`; outbox DynamoDB stream → `outbox_publisher` | Standard mode; no SQS provisioned-mode EPU charge |
| Messaging | One standard `orders_queue` and three standard DLQs (`orders_dlq`, `outbox_publisher_dlq`, `notification_dlq`), SSE-SQS | Per SQS request; no charge for idle queues/DLQ retention itself |
| Database | Four on-demand DynamoDB tables (`orders`, `inventory`, `idempotency`, `outbox`), PITR enabled on all four, streams on `orders` and `outbox`, AWS-owned encryption | Per read/write request unit + storage + PITR; Streams reads by Lambda triggers are excluded (below) |
| Notifications | Two SNS topics (`order-notifications`, `order-operations-alerts`) using `alias/aws/sns`; optional email subscription on the ops topic only | Per publish request + SNS SSE KMS request charges; email delivery only if the optional subscription is created and confirmed |
| Observability | Nine CloudWatch log groups (eight Lambdas + API Gateway) with 400-day retention, 14 standard-resolution alarms, one custom dashboard, one access-log metric filter, EMF metrics | Log ingestion/storage + custom metrics + alarms + dashboard; no Terraform-managed scheduler or Logs Insights queries |
| Identity | One Cognito user pool (Essentials default tier), resource server with three scopes, public app client, API Gateway JWT authorizer | Per monthly active user (MAU) |
| Terraform state (separate bootstrap config only, not deployed) | One protected S3 state bucket (versioning, SSE-S3, lifecycle rules) and unattached per-environment least-privilege IAM policies in `infrastructure/bootstrap/` | **Not included** in the scenario totals below; if ever created, S3 storage (including noncurrent versions retained up to 365 days) and request charges apply. No DynamoDB lock table is created. |

No NAT Gateway, VPC, customer-managed KMS key, provisioned concurrency, application
S3 bucket, WAF, EventBridge schedule, or other always-on compute resource is defined
in the application Terraform. The separate, never-applied
`infrastructure/bootstrap/` configuration defines one protected S3 state bucket;
it is not part of the scenario totals and **no bucket exists today**.

## Official rates used (2026-12-31, `ap-south-1`)

All rates below were checked on **2026-12-31** against the official AWS pricing
pages and the AWS Price List API JSON for `ap-south-1`.

| Service / meter | Rate used (no-Free-Tier model) | Official source(s) |
|---|---|---|
| API Gateway HTTP API requests | **$1.05 per million** requests (first 300M tier) | <https://aws.amazon.com/api-gateway/pricing/> |
| Lambda requests | **$0.20 per million** requests | <https://aws.amazon.com/lambda/pricing/> |
| Lambda compute (x86_64) | **$0.0000166667 per GB-second** | <https://aws.amazon.com/lambda/pricing/> |
| SQS standard requests | **$0.40 per million** requests | <https://aws.amazon.com/sqs/pricing/> |
| DynamoDB on-demand writes | **$0.71 per million** write request units (WRU) | <https://aws.amazon.com/dynamodb/pricing/on-demand/>, <https://aws.amazon.com/dynamodb/pricing/> |
| DynamoDB on-demand reads | **$0.1425 per million** read request units (RRU) | <https://aws.amazon.com/dynamodb/pricing/on-demand/>, <https://aws.amazon.com/dynamodb/pricing/> |
| DynamoDB standard table storage | **$0.285 per GB-month** | <https://aws.amazon.com/dynamodb/pricing/> |
| DynamoDB point-in-time recovery | **$0.228 per GB-month** | <https://aws.amazon.com/dynamodb/pricing/> |
| DynamoDB Streams reads | **$0.228 per million** read request units beyond free allowance; **not charged for Lambda DynamoDB Streams trigger `GetRecords`** (unless Lambda Managed Instances is used) | <https://aws.amazon.com/dynamodb/pricing/>, <https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_StreamsUsage.html> |
| DynamoDB transactional capacity | Transactional writes consume **2 WRU per item ≤1 KB** (including `ConditionCheck`); canceled transactions still consume capacity for attempted items | <https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/transaction-apis.html#transaction-capacity-handling>, <https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/read-write-operations.html> |
| SNS publish/API requests | **$0.50 per million** requests (standard topics) | <https://aws.amazon.com/sns/pricing/> |
| SNS email delivery (optional ops email only) | **$0.00002 per notification** (first 1,000 free allowance excluded) | <https://aws.amazon.com/sns/pricing/> |
| CloudWatch Logs ingestion (Standard class) | **$0.67 per GB** | <https://aws.amazon.com/cloudwatch/pricing/> |
| CloudWatch Logs storage | **$0.03 per GB-month** | <https://aws.amazon.com/cloudwatch/pricing/> |
| CloudWatch custom metrics | **$0.30 per metric-month** (first 10,000 tier) | <https://aws.amazon.com/cloudwatch/pricing/> |
| CloudWatch standard alarms | **$0.10 per alarm metric-month** | <https://aws.amazon.com/cloudwatch/pricing/> |
| CloudWatch custom dashboards | **$3.00 per dashboard-month** (charged in no-Free-Tier model; this dashboard already references >50 metric series) | <https://aws.amazon.com/cloudwatch/pricing/> |
| CloudWatch `PutMetricData` requests | **$0.01 per 1,000 requests** (not used for EMF extraction or metric filters; only relevant if the optional script publishes metrics) | <https://aws.amazon.com/cloudwatch/pricing/> |
| CloudWatch Logs Insights scans | **$0.0067 per GB scanned** (not included in baseline; no query is run by Terraform) | <https://aws.amazon.com/cloudwatch/pricing/> |
| Cognito Essentials tier | **$0.015 per MAU** (flat `ap-south-1` Essentials rate; Tier default is Essentials because Terraform does not set `user_pool_tier`) | <https://aws.amazon.com/cognito/pricing/>, <https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-sign-in-feature-plans.html>, <https://docs.aws.amazon.com/cognito-user-identity-pools/latest/APIReference/API_CreateUserPool.html> |
| X-Ray traces stored | **$5.00 per million** traces | <https://aws.amazon.com/xray/pricing/> |
| X-Ray traces retrieved/accessed | **$0.50 per million** traces (not included in baseline) | <https://aws.amazon.com/xray/pricing/> |
| Lambda Active tracing sampling | **1 request/second reservoir + 5% of additional requests** per function; **not configurable** for Lambda functions | <https://docs.aws.amazon.com/lambda/latest/dg/services-xray.html> |
| Data transfer out to internet | **$0.1093 per GB** for the first 10 TB/month (the global 100 GB Free Tier allowance is excluded and charged from the first GB) | <https://aws.amazon.com/ec2/pricing/on-demand/> (data transfer), AWS Price List API `AWSDataTransfer` |
| KMS requests for SNS SSE (`alias/aws/sns`) | **$0.03 per 10,000 requests**; AWS-managed keys have **no monthly key-creation/storage fee** | <https://aws.amazon.com/kms/pricing/>, <https://docs.aws.amazon.com/sns/latest/dg/sns-key-management.html> |
| SQS Lambda event source mapping provisioned mode (EPU) | **$0.0097 per EPU-hour** only in provisioned mode; **excluded** because Terraform leaves the event source mappings in default/standard mode | <https://aws.amazon.com/lambda/pricing/>, <https://docs.aws.amazon.com/lambda/latest/dg/services-sqs-scaling.html> |

AWS Price List API extracts used for verification: offer files for
`AmazonApiGateway`, `AWSLambda`, `AWSQueueService`, `AmazonDynamoDB`,
`AmazonSNS`, `AmazonCloudWatch`, `AmazonCognito`, `AWSXRay`, `AWSDataTransfer`,
and `awskms` for `ap-south-1`, plus the pricing pages above. Link:
<https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/index.json>.

## Modeling assumptions

All scenarios are **estimates**, not measured AWS bills. The assumptions below are
kept deliberately visible so the arithmetic can be reproduced and challenged.

### Common assumptions

- **Billing month:** 730 hours (30.42 days). All prices are USD list prices with no
  Free Tier, discounts, credits, or tax.
- **One environment, one region, one region-local stack.** Request and response
  payloads are far below API Gateway's 512 KB billing increment, so each API call
  is one billable request.
- **Order shape:** each new order has one line item / one unique SKU, and each
  DynamoDB item is ≤1 KB for request-unit and storage calculations. Multi-SKU orders
  add one inventory `ConditionCheck`/`Update` and one read per additional unique SKU
  (and therefore more WRU/RRU).
- **Route traffic split:** per 100 new orders, assume 5 duplicate POSTs (same key),
  250 status reads (`GET /orders/{order_id}`), and 45 inventory reads
  (`GET /sales/{sale_id}/inventory`). Total API requests = **4.0 × new orders**
  (1.05 POST + 2.50 status + 0.45 inventory).
- **Terminal outcomes:** all rejected orders in these scenarios are
  `rejected_out_of_stock`; no `rejected_price_changed`, no idempotency payload
  conflicts (HTTP 409), no retries, no duplicate SQS deliveries, no DLQ traffic, and
  no throttled/429 responses in the baseline.
- **Lambda batch sizes and durations:**
  - `place_order`: every POST order request, average 150 ms at 256 MB (0.25 GB).
  - `order_status`: every status read, 50 ms.
  - `inventory`: every inventory read, 80 ms.
  - `process_order`: average SQS batch fill of 1 (A), 5 (B), 8 (C); average
    invocation duration = `0.05 s + 0.15 s × batch fill`.
  - `outbox_publisher`: average stream batch fill of 1 (A), 5 (B), 8 (C); duration =
    `0.05 s + 0.06 s × batch fill`.
  - `notify`: orders stream emits 2 records per order (INSERT for `queued`, MODIFY
    for terminal state); average stream batch fill of 1 (A), 5 (B), 8 (C); duration =
    `0.05 s + 0.03 s × records per batch`.
  - `validate_order` and `inventory_admin`: 0 invocations in these scenarios (the
    legacy public route is removed; `inventory_admin` is direct-invocation only).
  - Actual latency and batch fill will differ on real AWS; these are planning
    assumptions, not benchmarks.
- **DynamoDB request units** (one SKU per order; strong reads = 1 RRU, eventually
  consistent Query = 0.5 RRU per ≤4 KB, standard writes = 1 WRU, transactional
  actions = 2 WRU per item):
  - New order `place_order`: 1 RRU idempotency read + 1 RRU unit-price read;
    transaction = 3 Puts + 1 inventory ConditionCheck = **8 WRU**.
  - Duplicate POST replay: 1 RRU idempotency read + 1 RRU order read = **2 RRU**;
    no writes.
  - `process_order`: transaction = inventory Update + order Update = **4 WRU**
    whether confirmed or canceled/rejected.
  - Rejected order additionally needs 1 RRU to classify the failed inventory row
    and 1 WRU for the conditional terminal-status update.
  - `outbox_publisher`: 1 RRU outbox read + 1 WRU status update per order.
  - `order_status`: 1 RRU per read; `inventory`: 0.5 RRU per Query.
  - Per order totals: **WRU = 13 + rejection_fraction**;
    **RRU = 3 + rejection_fraction + 2×(duplicate POSTs) + status reads +
    0.5×inventory reads**.
- **DynamoDB storage:** assumed steady state after 12 months of traffic with no
  deletion of orders or outbox rows; `orders` and `outbox` each grow by one 1 KB
  item per new order per month. `idempotency` rows have a 24-hour TTL and are
  negligible; `inventory` is approximated at 0.001 GB. Storage and PITR are charged
  on the same estimated stored GB.
- **DynamoDB Streams:** no charge for `GetRecords` calls made by the two Lambda
  event source mappings (AWS exception for Lambda-triggered Streams reads). No
  other Streams consumers exist. Direct `GetRecords` consumers or Lambda Managed
  Instances would change this.
- **SQS:** outbox publisher sends one `SendMessage` per order; Lambda's SQS event
  source performs one `ReceiveMessage` and one `DeleteMessageBatch` per average
  batch (batch fill 1, 5, 8 for A/B/C). No empty-poll requests, retries, or DLQ
  requests are included in the baseline. Payloads are far below 64 KB, so one
  request per action. Lambda's default SQS pollers do long-poll even when the
  queue is idle, so real low-traffic bills will include empty-poll requests not
  counted here; as a sensitivity, 1,000,000 empty `ReceiveMessage` requests would
  add **$0.40/month** at the checked rate.
- **SNS:** publishes are sent only for confirmed orders (terminal rejection
  events are ignored by `notify`). No customer subscription is created in
  Terraform, so no customer delivery charges (email/SMS/HTTP) are included.
- **KMS:** two SNS topics with `alias/aws/sns`; using the official SNS estimate
  formula `R = B / D × 2P` with a 730-hour month, 300-second data-key reuse, one
  publishing principal and two topics gives 35,040 KMS requests/month,
  `35,040 × $0.03 / 10,000 = $0.105/month`. No customer-managed key monthly fee.
- **CloudWatch logs:** assume **1 KB per API request** (access log), **1 KB per
  Lambda invocation** (structured JSON logs), and **1 KB per new order** for EMF
  stdout lines. All nine log groups have 400-day retention. Ingestion is charged in
  the month; storage is shown at **400-day retention steady state** (`ingested GB ×
  400/30.42 × $0.03`). Early-month storage is lower while retention fills.
- **CloudWatch metrics:** EMF extraction and the metric filter do not call
  `PutMetricData`; they create custom metric series. Baseline assumes **4 active
  custom metric series per environment**:
  `OrdersSubmitted`, `DuplicateOrderReplays`, `OrdersConfirmed`, and
  `OrderRejections` with `Outcome=out_of_stock` (all are emitted by these scenarios).
  `IdempotencyConflicts`, `OrderRejections` with `Outcome=price_changed`,
  `ApiGateway429Count`, and the three script-published metrics are absent in the
  baseline because no conflict/429/script call occurs. Each active series is
  conservatively treated as a full metric-month (no hourly proration). The metric
  filter itself has no separate monthly filter fee; matching log events would
  create the `ApiGateway429Count` custom metric series. If all 10 possible custom
  streams exist, add **$1.80/month** (10 × $0.30 − 4 × $0.30). The dashboard is
  one custom dashboard referencing more than 50 metric series and is charged at
  $3.00/month; 14 standard alarms cost 14 × $0.10 = $1.40/month.
- **X-Ray:** Active tracing is enabled on all eight Lambdas and API Gateway tracing
  is not configured, so Lambda makes the sampling decision. AWS Lambda's fixed
  active-tracing sampling rate is **1 request/second plus 5% of additional requests**
  per function and cannot be configured for Lambda functions. At the modeled monthly
  volumes every active function averages below 1 invocation/second over 730 hours
  (the busiest, `order_status` in Scenario C, averages 0.48/second), so the baseline
  conservatively counts **every Lambda invocation as a stored trace**. Bursty traffic
  can sample fewer; retries or extra traffic add traces. Retrieval/scanning charges
  are excluded because this model assumes no trace queries.
- **Data transfer:** assume an average **0.5 KB outbound HTTP response** per API
  request and no other internet egress. Inbound data transfer and same-region
  service-to-service traffic are free; the excluded global 100 GB allowance is not
  applied.
- **Cognito:** MAU estimates are distinct assumptions, not derived from order
  count. Essentials tier is flat $0.015/MAU; Terraform does not enable advanced
  security features or Plus/Lite tiers.
- **No alarms firing:** baseline assumes no CloudWatch alarm state transitions,
  no SNS operational-alert delivery, and no optional ops email delivery.

## The three scenarios

| Input | A. Development / light testing | B. Moderate flash sale | C. Higher-volume stress |
|---|---:|---:|---:|
| New orders per month | 1,000 | 50,000 | 500,000 |
| Duplicate POST replays per month (5%) | 50 | 2,500 | 25,000 |
| `POST` requests per month (new + duplicate) | 1,050 | 52,500 | 525,000 |
| Status GET requests per month (2.5 × orders) | 2,500 | 125,000 | 1,250,000 |
| Inventory GET requests per month (0.45 × orders) | 450 | 22,500 | 225,000 |
| **Total API requests per month** | **4,000** | **200,000** | **2,000,000** |
| Orders confirmed / rejected out of stock | 700 / 300 (70% / 30%) | 20,000 / 30,000 (40% / 60%) | 50,000 / 450,000 (10% / 90%) |
| Cognito MAU | 20 | 5,000 | 50,000 |
| Average `process_order` batch fill | 1 | 5 | 8 |
| Average `outbox_publisher` stream batch fill | 1 | 5 | 8 |
| Average `notify` stream batch fill | 1 | 5 | 8 |
| SQS messages (one per new order) | 1,000 | 50,000 | 500,000 |
| SQS API requests (send + receive + delete batches) | 3,000 | 70,000 | 625,000 |
| DynamoDB RRU | 6,125 | 321,250 | 3,362,500 |
| DynamoDB WRU | 13,300 | 680,000 | 6,950,000 |
| DynamoDB stored data (12-month steady state) | 0.024 GB | 1.147 GB | 11.461 GB |
| Lambda invocations | 8,000 | 240,000 | 2,250,000 |
| Lambda GB-seconds | 197.1 | 7,856.3 | 76,687.5 |
| Log ingestion (estimated) | 0.012 GB | 0.467 GB | 4.530 GB |
| Log storage at 400-day steady state | 0.163 GB | 6.146 GB | 59.577 GB |
| SNS publish requests (confirmed orders only) | 700 | 20,000 | 50,000 |
| X-Ray traces stored (all Lambda invocations) | 8,000 | 240,000 | 2,250,000 |
| Data transfer out (estimated at 0.5 KB/API request) | 0.0019 GB | 0.095 GB | 0.954 GB |

## Scenario A — development / light testing

Monthly estimate: **$6.09**. Almost all of this is fixed monitoring (14 alarms,
one custom dashboard, four active custom metric streams) plus Cognito MAU; all
other usage charges total about $0.19.

| Service / cost component | Calculation | Monthly cost (USD) |
|---|---|---:|
| API Gateway HTTP API | 4,000 × $1.05/M | 0.004 |
| Lambda requests + compute | 8,000 × $0.20/M + 197.1 GB-s × $0.0000166667 | 0.005 |
| SQS requests | 3,000 × $0.40/M | 0.001 |
| DynamoDB request units | 6,125 RRU × $0.1425/M + 13,300 WRU × $0.71/M | 0.010 |
| DynamoDB storage + PITR | 0.024 GB × ($0.285 + $0.228) | 0.012 |
| SNS publish requests + KMS requests | 700 × $0.50/M + 35,040 × $0.03/10k | 0.105 |
| CloudWatch logs (ingest + 400-day storage) | 0.012 GB × $0.67 + 0.163 GB × $0.03 | 0.013 |
| CloudWatch alarms/dashboard/4 custom metrics | 14 × $0.10 + $3.00 + 4 × $0.30 | 5.600 |
| Cognito Essentials MAU | 20 × $0.015 | 0.300 |
| X-Ray stored traces | 8,000 × $5/M | 0.040 |
| Data transfer out | 0.0019 GB × $0.1093 | 0.000 |
| **Total (components rounded; sum ≈ $6.09)** | | **$6.09** |

**Main cost drivers:** CloudWatch alarms/dashboard/custom metrics (about 92% of
the total) and Cognito MAU (about 5%). **Assumptions/exclusions:** sparse traffic
with batch fill 1; no retries, alarms, script runs, Logs Insights queries, or
customer delivery endpoints.

## Scenario B — moderate flash-sale activity

Monthly estimate: **$83.96**. Cognito Essentials MAU dominates ($75.00, ~89% of
the total), followed by fixed CloudWatch monitoring ($5.60) and X-Ray stored
traces ($1.20). DynamoDB request, storage/PITR, Lambda, and logs costs remain
small at these estimates.

| Service / cost component | Calculation | Monthly cost (USD) |
|---|---|---:|
| API Gateway HTTP API | 200,000 × $1.05/M | 0.210 |
| Lambda requests + compute | 240,000 × $0.20/M + 7,856.3 GB-s × $0.0000166667 | 0.179 |
| SQS requests | 70,000 × $0.40/M | 0.028 |
| DynamoDB request units | 321,250 RRU × $0.1425/M + 680,000 WRU × $0.71/M | 0.529 |
| DynamoDB storage + PITR | 1.147 GB × ($0.285 + $0.228) | 0.588 |
| SNS publish requests + KMS requests | 20,000 × $0.50/M + 35,040 × $0.03/10k | 0.115 |
| CloudWatch logs (ingest + 400-day storage) | 0.467 GB × $0.67 + 6.146 GB × $0.03 | 0.497 |
| CloudWatch alarms/dashboard/4 custom metrics | 14 × $0.10 + $3.00 + 4 × $0.30 | 5.600 |
| Cognito Essentials MAU | 5,000 × $0.015 | 75.000 |
| X-Ray stored traces | 240,000 × $5/M | 1.200 |
| Data transfer out | 0.095 GB × $0.1093 | 0.010 |
| **Total (components rounded; sum ≈ $83.96)** | | **$83.96** |

**Main cost drivers:** Cognito MAU ($75.00) and fixed CloudWatch
alarms/dashboard/metrics ($5.60). **Assumptions/exclusions:** 40% of orders confirm
and 60% are terminal out-of-stock rejections; batch fill 5; no retries, duplicate
SQS deliveries, alarms, or stuck-order script runs; no customer delivery
subscriptions.

## Scenario C — higher-volume stress scenario

Monthly estimate: **$787.28**. Cognito Essentials MAU dominates ($750.00, ~95% of
the total), followed by X-Ray stored traces ($11.25). DynamoDB storage/PITR,
requests, and CloudWatch logs grow visibly at this volume but remain secondary to
Cognito and fixed monitoring.

| Service / cost component | Calculation | Monthly cost (USD) |
|---|---|---:|
| API Gateway HTTP API | 2,000,000 × $1.05/M | 2.100 |
| Lambda requests + compute | 2,250,000 × $0.20/M + 76,687.5 GB-s × $0.0000166667 | 1.728 |
| SQS requests | 625,000 × $0.40/M | 0.250 |
| DynamoDB request units | 3,362,500 RRU × $0.1425/M + 6,950,000 WRU × $0.71/M | 5.414 |
| DynamoDB storage + PITR | 11.461 GB × ($0.285 + $0.228) | 5.879 |
| SNS publish requests + KMS requests | 50,000 × $0.50/M + 35,040 × $0.03/10k | 0.130 |
| CloudWatch logs (ingest + 400-day storage) | 4.530 GB × $0.67 + 59.577 GB × $0.03 | 4.822 |
| CloudWatch alarms/dashboard/4 custom metrics | 14 × $0.10 + $3.00 + 4 × $0.30 | 5.600 |
| Cognito Essentials MAU | 50,000 × $0.015 | 750.000 |
| X-Ray stored traces | 2,250,000 × $5/M | 11.250 |
| Data transfer out | 0.954 GB × $0.1093 | 0.104 |
| **Total (components rounded; sum ≈ $787.28)** | | **$787.28** |

**Main cost drivers:** Cognito MAU ($750.00), then X-Ray stored traces ($11.25),
DynamoDB storage + PITR ($5.88), CloudWatch monitoring ($5.60), DynamoDB request
units ($5.41), and CloudWatch logs ($4.82). **Assumptions/exclusions:** 90% of orders are terminal
out-of-stock rejections (which still consume transaction capacity and add a read
and terminal-status write); batch fill 8; 12-month storage accumulation; no retries,
DLQ traffic, alarms, or script runs.

For perspective, a 100,000-order/month workload with 10,000 MAU would already cost
**$150.00/month in Cognito Essentials alone** at the checked rate, before any other
service. The prior `$7–19/month` figure did not include such a transparent
assumption and is not supported.

## Fixed, usage-based, optional, and one-time costs

### Fixed or mostly fixed while the stack exists

- **CloudWatch alarms:** 14 × $0.10 = **$1.40/month**.
- **CloudWatch dashboard:** one custom dashboard with >50 metric series =
  **$3.00/month** (charged in this no-Free-Tier model).
- **Custom metrics:** each existing time series is $0.30/month. Baseline has 4
  active series = **$1.20/month**; all 10 possible streams would be
  **$3.00/month**.
- **SNS SSE KMS request estimate:** **≈$0.11/month** for the two topics even at
  low traffic (AWS-managed key, no monthly key fee).
- **CloudWatch log storage:** recurring while retained logs exist; scales with
  ingested volume and 400-day retention (see scenarios). Deleting the stack deletes
  the log groups; retention is not a post-destroy archive.
- Serverless request-based services (API Gateway, Lambda, SQS, DynamoDB on-demand,
  SNS publishes, X-Ray, Cognito) have no fixed monthly fee, but usage charges apply
  per request/MAU. DynamoDB storage/PITR and retained logs continue to cost money
  while data remains.

### Usage-based

API Gateway requests, Lambda invocations/GB-seconds, SQS requests, DynamoDB
RRU/WRU and storage/PITR, SNS publish requests and email delivery (if subscribed),
CloudWatch log ingestion/storage, custom metric series once emitted, X-Ray stored
traces, Cognito MAU, and internet data transfer.

### Optional or external (not created by Terraform)

- **Stuck-order script (`scripts/check_stuck_orders.py`) with `--publish-metrics`:**
  no scheduler exists in Terraform, so there is no fixed Terraform cost. Each run
  performs DynamoDB scans over `orders`/`outbox` and reads `orders_dlq` attributes,
  and publishes up to 3 custom metric series (`PendingOutboxEvents`,
  `StuckQueuedOrders`, `StuckPendingOutboxEvents`). If those series do not already
  exist, they add up to **$0.90/month**; `PutMetricData` requests add roughly
  $0.01 per 1,000 requests (negligible for daily runs). Scan read cost grows with
  table size × run frequency: using the 12-month steady-state table sizes above
  and an illustrative 0.5 RRU per 4 KB eventually consistent scan, daily scans
  add roughly **$0.6/month at Scenario B** and **$6/month at Scenario C** (one pass
  over orders + outbox; actual cost depends on item sizes/projection and scan
  frequency). An external EventBridge Scheduler or cron host would add its own
  charges (not estimated here).
- **Optional operations email subscription:** only created when
  `alarm_notification_email` is non-empty. Email delivery is $0.00002 per
  notification (Free Tier excluded); this is negligible unless alarms repeatedly
  flap. The subscription must be manually confirmed before delivery works.
- **Customer notification delivery:** Terraform creates no customer subscribers on
  `order-notifications`. If email/SMS/HTTP subscribers are added later, SNS
  delivery charges apply (email $0.00002/notification, HTTP delivery rates, SMS
  per-country rates) and customer PII would flow to those subscribers.
- **CloudWatch Logs Insights queries:** $0.0067/GB scanned, not included in
  baseline because Terraform runs no queries. Incident investigation using Insights
  incurs this charge.
- **Dashboard API/GetMetricData requests, alarm state-change SNS/email deliveries,
  additional alarms, high-resolution alarms, customer-managed KMS keys, provisioned
  Lambda concurrency, SQS provisioned-mode EPUs, or a Logs Insights/CloudWatch
  query workload:** not included; add usage charges if adopted.
- **CloudFront + WAF, REST API, VPC/NAT, multi-region replication, or a managed
  scheduler:** not provisioned and not priced here. These are proposed future
  hardening/availability choices, not existing costs.

### One-time or temporary costs

- **Initial deployment/verification:** no paid one-time resource is defined by
  Terraform. A post-deploy smoke test uses a negligible number of requests;
  because this stack has never been deployed, any future deployment will incur
  the first month's usage plus log storage that initially ramps toward the 400-day
  steady state.
- **A deployed load test (not performed):** would add usage charges according to
  its request/order volume and would generate logs retained for 400 days. No
  historical load test has run against AWS; the local Moto harness costs **$0**.
- **Destroying the stack:** `terraform destroy` stops the recurring charges for
  alarms, dashboard, queues, tables, topics, and Lambda roles, but does not produce
  a bill credit for usage already incurred, and deletes the log groups (no
  long-term archive remains unless copied elsewhere first).

## Cost risks and proposed safeguards

These are risks of the proposed deployment; none of the safeguards below are
implemented unless they already appear in Terraform (alarms, route throttling, and
reserved concurrency are implemented and are noted as such).

| Risk | Why it can increase cost | Proposed safeguard (not implemented unless noted) |
|---|---|---|
| Runaway retries / redelivery amplification | SQS redelivery, Lambda `ReportBatchItemFailures`, Streams retries up to 5 attempts/1 hour, or a persistent downstream failure can repeatedly invoke `process_order`/`notify`/`outbox_publisher`, consuming Lambda, SQS, DynamoDB, and SNS requests. | Existing DLQs and 14 alarms catch failures after they start; add a budget and investigate alarm storms. Bound retry counts and alarm on retry/error-rate spikes. |
| Empty or high-volume SQS polling | Lambda's default SQS pollers long-poll continuously; idle polls and retry-heavy traffic are SQS requests ($0.40/M). | No-eup standard mode avoids provisioned EPU charges; monitor queue/request volume and budget for idle polling. |
| Log volume / 400-day retention | Each GB ingested costs $0.67 and remains at $0.03/GB-month for 400 days; verbose logs or load tests amplify both. | Logs use structured JSON without PII; propose shorter retention for non-production, log-level controls, and log-volume alarms/budgets. Existing retention is 400 days for all nine log groups. |
| CloudWatch custom metrics and dashboard growth | Every new dimension combination creates another $0.30/metric-month series; all 10 documented streams — including the three optional script-published metrics — cost $3.00/month; any additional unnamed series adds $0.30/series/month; adding environments multiplies dashboards/alarms/metrics/logs. | Existing dimensions are bounded (Environment, Outcome) by design/tests; propose per-environment budgets and review before adding dimensions, dashboards, or environments. |
| Stuck-order scans | Script scans tables and publishes metrics; frequency and table size drive read cost and log/API use. | No schedule exists today; if scheduled externally, cap frequency, use monthly budgets, and run `--fail-on-findings` rather than high-frequency scans. |
| Stuck queued orders / outbox backlog | Backlogged orders may be retried or scanned repeatedly and retain storage. | Existing alarms on queue age, DLQ depth, iterator age, errors, throttles, and API 5xx; runbook describes remediation. No auto-remediation. |
| Alarm flapping / optional ops email | Alarm state changes publish SNS requests and, if the email subscription is confirmed, each email costs $0.00002. | Optional email defaults off; confirm subscription before relying on it; add anomaly/rate review and avoid noisy thresholds. |
| DynamoDB storage/PITR growth | Orders and outbox rows are retained indefinitely; PITR doubles the storage-rate footprint ($0.285 + $0.228 per GB-month); 12-month steady state is assumed in the model. | PITR is enabled by design for recovery; propose lifecycle/TTL or archival policy for old orders/outbox if long-term retention is not required. |
| Cognito MAU | At $0.015 per MAU in Essentials, 10,000 MAU = $150/month and 100,000 MAU = $1,500/month. | Confirm the intended tier and MAU forecast before deployment; the user pool is invite-only/admin-created, MFA enabled, with no self-signup. |
| Data transfer / internet egress | Large response payloads or added subscribers increase egress; global 100 GB Free Tier is excluded here. | Keep API responses small (currently allowlisted/tiny) and monitor usage. |
| Logs Insights, trace retrieval, and dashboard queries | Ad-hoc investigations and frequent dashboard/API queries add scan/retrieval/API charges beyond baseline. | Use correlation IDs for targeted log filters and budget for incident queries; X-Ray Active tracing is enabled with Lambda's fixed, non-configurable sampling, while trace retrieval is billed separately. |
| Multi-environment copies | Each extra environment adds its own dashboard, 14 alarms, custom metric streams, Cognito MAU, and logs. | Confirm environment count and set budgets per environment before applying. |

**Practical safeguards to add before a real deployment (proposed, not currently
in this repository):** AWS Budgets with actual and forecasted-cost alerts, an AWS
Billing alarm or Cost Anomaly Detection, a tag-based cost allocation report
(`Project`, `ManagedBy`, `Environment`), and a review of log retention and alarm
thresholds per environment. Terraform already includes native route throttling
(50 req/s steady, 100 burst by default), Lambda reserved concurrency, and 14
operational alarms; those limit or detect some failure modes but are not a
substitute for a budget. The provider's `default_tags` adds `Environment` to
taggable application resources (configured in Phase 8.6, not deployed), while
`Project` and `ManagedBy` come from the existing tag variable; activating these as
cost-allocation tags in AWS Billing is an account-level manual step not automated
here. **No AWS Budgets resource, CloudWatch billing alarm, or Cost Anomaly
Detection exists in this repository.** The deployment documentation requires a
manually configured billing budget and spending alerts before creating any paid
resource.

## Terraform state and deployment safeguards (Phase 8.6 cost impact)

- **State bucket cost is not in the scenario totals.** The application scenario
  estimates above cover the application Terraform only. The separate
  `infrastructure/bootstrap/` state bucket has never been created; if it is later
  applied, it adds S3 storage for current and noncurrent state versions (noncurrent
  versions expire after 365 days), S3 request/versioning charges, and any optional
  future hardening costs (such as access logging or replication). Those charges are
  not estimated here and must be covered by the billing budget. There is no
  DynamoDB lock table cost because S3-native locking (`use_lockfile = true`) is
  used.
- **Protection flags do not change the modeled rates.** DynamoDB
  `deletion_protection_enabled = true` and `prevent_destroy` on all four tables do
  not replace PITR; **PITR enabled on all four** tables remains the existing billed
  configuration included in the model. Cognito deletion protection, the Cognito
  `prevent_destroy`, and the state bucket `prevent_destroy` add no separate line
  item in this estimate (but can prevent a planned destroy until reviewed and
  removed). Log retention remains **400-day retention** on all nine log groups;
  no retention change was made in Phase 8.6.
- **Tags, naming, and account guard are configured, not enforced billing limits.**
  Environment-specific resource naming, the `Environment` tag via `default_tags`,
  and the separate state keys (`flashrush/dev/terraform.tfstate`,
  `flashrush/staging/terraform.tfstate`, `flashrush/production/terraform.tfstate`)
  are statically configured. The provider `allowed_account_ids` guard with required
  `expected_aws_account_id` prevents silently targeting the wrong account (it has
  no direct cost impact). AWS cost-allocation tag activation is not automated, and
  tags do not enforce budgets.
- **Billing alerting is not implemented.** AWS Budgets, CloudWatch billing alarms,
  and Cost Anomaly Detection are not implemented in Terraform; they are manual
  prerequisites before creating paid resources.
- **An estimate is not a guarantee or a spending cap.** The totals above assume no retries,
  retry/redelivery traffic, idle polling beyond the noted baseline, DLQ traffic,
  alarm flapping, script runs, Logs Insights scans, unusual **data transfer**, or
  extra **monitoring** series. Real charges can exceed the estimate from **logs**
  (ingest/storage over 400 days), **retries** and duplicate deliveries, **polling**
  (including idle SQS long-poll requests), **data transfer** (unexpected egress),
  and **monitoring** (additional custom metric series at `$0.30/series/month`,
  dashboards, alarms, X-Ray, and trace retrieval), plus state-bucket S3 charges if
  created. Configure AWS Budgets with actual and forecasted thresholds and spending
  alerts (and a billing alarm/Cost Anomaly Detection) before creating paid
  resources; budgets are alerts, not hard spending caps, and notifications can be
  delayed.

## What is not included

- Any Free Tier allowance or promotional credit (all usage is priced from unit 1).
- Taxes, AWS Support plan fees, AWS Marketplace purchases, or negotiated discounts.
- Customer-side compute, mobile/web clients, DNS/domain registration, TLS
  certificates, or third-party observability/on-call tooling.
- AWS WAF, CloudFront, REST API, VPC/NAT, Secrets Manager, S3, CloudTrail data
  events, GuardDuty, Security Hub, Config, or customer-managed KMS keys — none are
  provisioned in the application Terraform. The separate `infrastructure/bootstrap/`
  configuration defines one S3 state bucket but has never been applied; its S3
  storage/request costs are not included in scenario totals.
- AWS Budgets, CloudWatch billing alarms, and Cost Anomaly Detection are not
  provisioned; they are external prerequisites before creating paid resources.
- Customer SNS delivery endpoints (none are created by Terraform), optional ops
  email deliveries, CloudWatch Logs Insights scans, X-Ray trace retrieval, or
  CloudWatch dashboard/API query charges.
- Provisioned Lambda concurrency, SQS provisioned-mode EPU charges, Lambda Managed
  Instances, or a managed scheduler.
- Retry/duplicate traffic, DLQ messages, 409 idempotency conflicts, price-change
  rejections, 429 throttling, or CloudWatch alarms firing (all are usage/risk
  sensitivities, not baseline assumptions).
- Actual AWS measured bills: this is a list-price estimate. Re-check prices,
  region, MAU tier, and traffic before deploying.

## Local testing cost

**$0.** `pytest`, Moto-based integration tests, the local load-test harness, and
Terraform `fmt`/`init -backend=false`/`validate`/Checkov run locally without AWS
credentials or AWS resources. The historical load tests in `results/` used the
local Moto harness only; their numbers are not AWS throughput or capacity
measurements (see `docs/load-testing.md`).

## Cleanup / destroy instructions

Nothing is deployed today, so there is nothing to destroy. Deletion protection and
`prevent_destroy` lifecycle guards are now configured on the four DynamoDB tables,
the Cognito user pool, and the bootstrap state bucket, so an accidental
`terraform destroy` is intentionally blocked. If this configuration is ever
destroyed after explicit approval, first follow the reviewed intentional-replacement
procedure in [`docs/deployment.md`](deployment.md) (verified backups, approval, and
a reviewed change removing the protections); no destroy was run in this repository.

```bash
cd infrastructure/terraform
terraform plan -destroy   # future review only; blocked by protections until intentionally removed
# terraform destroy — never run as part of this repository's local validation or CI
```

CloudWatch log groups with `retention_in_days = 400` are deleted with the stack;
retention controls automatic expiry while the group exists, not preservation after
destroy. The dashboard, alarms, metric filter, tables (and their PITR backups),
queues, topics, Cognito user pool, and Lambda functions are also removed after
protections are intentionally removed. Custom metrics stop receiving data and
expire under CloudWatch's metric retention rules; any external schedules or
subscribers you added outside Terraform must be removed separately. The separate
bootstrap state bucket (and its local bootstrap state) is not destroyed by an
application destroy; removing it requires its own reviewed change after removing
its `prevent_destroy` guard and clearing versioned objects.
