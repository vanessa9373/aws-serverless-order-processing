# Recruiter Summary

**What it is:** FlashRush — a serverless flash-sale order-processing system. Clients call a
Cognito/JWT-protected API Gateway HTTP API to submit idempotent orders, read owner-only order
status, and inspect sale inventory. A transactional DynamoDB outbox feeds SQS and an atomic
inventory-reserving processor; DynamoDB Streams drive confirmation notifications with
partial-batch checkpointing and a DLQ. The original `validate_order` path remains internally
for regression coverage only; the unauthenticated legacy `POST /orders` route is removed.

**Status:** Implemented and locally verified; **never deployed to AWS**. Every Lambda handler
is real code tested against moto-mocked AWS or the local Moto harness, including SQS-to-DLQ
redrive, Cognito-shaped identity/ownership checks, transactional outbox delivery, atomic
inventory reservation, terminal rejection classification, and notification partial-batch
failure handling. The Terraform is offline `fmt`/`validate`/Checkov-clean. No `terraform
plan`, `apply`, or `destroy` has been run, so live Cognito/JWT, IAM, Lambda packaging,
managed Streams/SQS/SNS delivery, CloudWatch alarms/EMF extraction, and AWS cost/quota/load
behavior remain unverified. Current verification counts are recorded in `docs/testing.md`.

**Why it's relevant to Solutions Architect / Cloud Engineer / DevOps roles:**
- Demonstrates distributed-systems failure-mode thinking: customer-scoped idempotency under
  at-least-once delivery, partial-batch-failure isolation, retry/DLQ mechanics verified
  against moto's SQS semantics, transactional outbox, and atomic stock reservation without
  overselling.
- API security: Cognito JWT authentication with per-route scopes, verified customer identity
  from token claims only, owner-only order status, customer-scoped idempotency, and
  read/admin inventory separation with a direct-invocation-only admin Lambda (ADR-005).
- Least-privilege IAM by construction — one dedicated role per Lambda, each scoped to exactly
  what its function touches, not a shared execution role (statically validated, not live-IAM
  simulated).
- Honest Checkov triage: findings consciously accepted with written justification (no VPC
  to avoid a NAT Gateway cost, AWS-managed vs. customer-managed KMS keys, API Gateway HTTP
  API's lack of direct WAF support, localhost development OAuth callback) rather than either
  blindly satisfying every rule or ignoring the scanner.
- Notification reliability and alert hygiene: partial-batch failure checkpoints by
  DynamoDB `SequenceNumber`, bounded retries with an encrypted `notification_dlq`, and
  operational CloudWatch alarms isolated on a dedicated `order-operations-alerts` SNS topic
  (no customer PII; optional email requires manual confirmation). Delivery is documented as
  at-least-once, never exactly-once (ADR-006).
- Practical observability: a per-environment CloudWatch dashboard covering API Gateway,
  all eight Lambdas, queues/DLQs, DynamoDB, stream iterator age, and business metrics;
  low-cardinality EMF business metrics separating expected order rejections from
  infrastructure errors; 14 operational alarms; a no-PII access-log 429 metric filter; and a
  stuck-order detection script that explicitly does not mistake SQS age for complete
  coverage (Phase 8.3). All of this is statically/moto validated only, not live-AWS tested.
- Cost awareness: a transparent, independently rebuilt `docs/cost-analysis.md` with official
  AWS list prices (checked 2026-12-31), a clearly marked proposed `ap-south-1` region
  assumption, Free Tier excluded, and three scenarios showing fixed vs. usage vs. optional
  costs. Local tests and load harness cost $0; no AWS deployment has occurred.

**30-second pitch:** "I built FlashRush, a serverless flash-sale order-processing system —
Cognito/JWT-protected API Gateway HTTP API, transactional DynamoDB outbox, SQS, an atomic
inventory-reserving processor, and DynamoDB Streams notifications with partial-batch
checkpointing and dead-lettering. It's not deployed to AWS, but the handlers and local Moto
harness are tested, including actually verifying SQS's retry-then-dead-letter-queue behavior
and no-oversell DB invariants, not just assuming they work. Operational alarms publish only
to a dedicated encrypted alert topic, separate from customer notifications, with no customer
PII; email alerts are optional and require manual subscription confirmation. The Terraform
passes offline validate and a Checkov scan with every skipped finding justified in writing.
The API is protected by Cognito JWT authorization with route scopes, per-customer order
ownership, and customer-scoped idempotency; notification delivery is honestly at-least-once,
never exactly-once. I also rebuilt the cost model from official AWS pricing with explicit
assumptions instead of quoting a stale estimate. The remaining limitations — no WAF on HTTP
API, localhost OAuth callback placeholder, unverified live AWS delivery/load/cost, and no
real AWS deployment — are called out directly rather than glossed over."
