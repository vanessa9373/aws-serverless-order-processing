# Interview Talking Points

## Likely questions and honest answers

**"How do you know the retry/DLQ actually works, not just that you configured it?"**
`tests/integration/test_pipeline.py::test_processing_failure_triggers_retry_then_dlq` sends a
message engineered to always fail, receives it twice against a real (moto-mocked) SQS queue
with `maxReceiveCount=2` and a 1-second visibility timeout, confirms the handler reports it as
a batch item failure both times without deleting it, then confirms a third receive attempt
returns nothing from the main queue and the message is sitting in the DLQ. That's SQS's actual
redrive behavior firing, not my code simulating it.

**"Why DynamoDB conditional writes instead of a dedup table or SQS FIFO?"**
ADR-001 covers this — the short version: a conditional write is atomic (no check-then-write
race), has no time window (SQS FIFO's dedup window is 5 minutes; a client retrying an hour
later wouldn't be caught by that), and needs one write instead of two.

**"What happens if `notify` fails to publish to SNS?"**
`notify` uses DynamoDB Streams partial-batch failure reporting: records are processed in order,
it stops at the first failure, and returns that record's DynamoDB `SequenceNumber` (not
`eventID`) as `batchItemFailures[].itemIdentifier`. Notifications already published earlier in
the batch stay checkpointed, so a retry starts from the failed record. If a failure has no
sequence number, the invocation fails loudly instead of being silently discarded; irrelevant
events return no failures. Terraform configures the event source mapping with
`ReportBatchItemFailures`, 5 retry attempts, a 3600-second maximum record age, batch bisect on
function error, and an `on_failure` destination on the encrypted standard `notification_dlq`,
with an alarm on the dedicated operational alert topic. Delivery is still **at-least-once**:
retries, stream redelivery, and SNS can duplicate a notification, so consumers must deduplicate
by `order_id`. Handler failure/retry behavior is tested locally/moto; the managed AWS event
source mapping retry and on-failure delivery are statically configured and not live-AWS
verified because the project has never been deployed.

**"Why is there a separate operational SNS topic?"**
Alarms were previously publishing onto the customer-facing `order-notifications` topic, which
mixed traffic and could send operational messages to customer subscribers (or customer
notifications to an ops mailbox). Phase 8.2 creates a dedicated encrypted
`order-operations-alerts` topic, routes every CloudWatch alarm only there, and keeps
operational alarm messages metadata-only with no customer PII. The ops email subscription is
optional: empty `alarm_notification_email` creates no subscription (no claimed email
delivery), and if configured AWS requires manual confirmation before any alert arrives. See
ADR-006.

**"How do you detect stuck orders, and does SQS queue age catch everything?"**
No — `ApproximateAgeOfOldestMessage` only sees messages sitting in SQS. An order can be
written `queued` to DynamoDB while its outbox event is still `PENDING` and never reaches
SQS, so queue age cannot detect it at all. Terraform includes an
`orders-queue-oldest-message-age` alarm and dashboard visibility, but explicitly documents
that caveat. `scripts/check_stuck_orders.py` covers the other states: it scans the `orders`
table for old `queued` orders, scans `outbox` for old `PENDING` records, and reports
`orders_dlq` depth; it is read-only by default, projects only timestamp/IDs (never payloads
or customer fields), and can optionally publish count-only `PendingOutboxEvents`,
`StuckQueuedOrders`, and `StuckPendingOutboxEvents` metrics with only the `Environment`
dimension. No scheduler is created by Terraform — periodic detection requires an external
runbook/scheduled job. I haven't run it against live AWS because the project has never been
deployed.

**"How do you keep observability metrics from leaking customer data or exploding costs?"**
Business metrics use CloudWatch EMF with only `Environment` and an optional small fixed
`Outcome` vocabulary (`out_of_stock`/`price_changed`) as dimensions — never order/customer/
sale IDs or other PII. Names, units, outcomes, and numeric values are validated, and tests
assert forbidden identifiers are absent. Expected rejections are counted separately from
Lambda errors. The single 429 metric filter reads the access-log JSON `status` field and
carries only `Environment`, with documented limitations (no native HTTP API 429 metric, no
data until a 429, custom metric cost, dashboard visibility only). The dashboard references
only existing resources and adds no public resources; it is one per environment.

**"Is this actually deployed anywhere?"**
No. `terraform validate` and Checkov both pass, but `terraform apply` has never been run —
I don't have AWS spend approved for this, so I built and verified everything I could without
provisioning real resources: moto for the application logic, `terraform validate`/`fmt` and
Checkov for the IaC.

**"What would you change with another week?"**
Deploy once to verify Cognito/JWT/IAM, Lambda packaging, DynamoDB Streams retry/on-failure
delivery to `notification_dlq`, SNS delivery, and email subscription confirmation for real;
add WAF protection via CloudFront or a REST API (AWS WAF cannot be attached directly to an
API Gateway HTTP API); replace the localhost placeholder Cognito callback with a production
HTTPS callback; add automated notification-DLQ recovery tooling and a confirmed paging
subscriber for operational alerts. Right now those pieces are validated statically and with
mocked tests, not by a live deploy-and-invoke test.

## Likely recruiter questions

**"Can I see it running?"**
Yes, locally: `python scripts/demo.py` runs all 7 required scenarios (valid order, invalid
order, duplicate order, processing failure, retry, DLQ, notification) against the real handler
code with mocked AWS — no deployment, no cost, no AWS account needed. `pytest tests/ -v` runs
the automated suite.
