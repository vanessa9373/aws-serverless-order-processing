# AWS Serverless Order Processing

A serverless order-processing pipeline that stays correct under retries, isolates failures
instead of losing them, and tells you when it can't process something — not just a happy-path
demo.

**Status: Deployment-ready architecture.** Every Lambda handler is real, tested code (12
passing tests against moto-mocked AWS, including a verified SQS retry-to-DLQ redrive). The
Terraform is `fmt`/`validate`/Checkov-clean. **Never deployed to AWS** — see
[`docs/deployment.md`](docs/deployment.md) and [`docs/limitations.md`](docs/limitations.md)
for exactly what that does and doesn't mean.

[![CI](https://github.com/vanessa9373/aws-serverless-order-processing/actions/workflows/ci.yml/badge.svg)](https://github.com/vanessa9373/aws-serverless-order-processing/actions/workflows/ci.yml)

---

## Business problem

Order intake has to survive retries without double-processing, isolate a genuinely broken
order instead of blocking every other order behind it, and give operations a clear signal (and
a place to look) when something needs a human. Full breakdown:
[`docs/requirements.md`](docs/requirements.md).

## Architecture

```
API Gateway → validate_order (Lambda) → SQS (+ DLQ) → process_order (Lambda, idempotent)
                                                              │
                                                    DynamoDB + Streams
                                                              │
                                                     notify (Lambda) → SNS
```

Full diagrams (sequence, failure path, trust boundary): [`docs/architecture.md`](docs/architecture.md).

## Major design decisions

- [ADR-001: Idempotency via DynamoDB conditional writes](docs/decisions/001-idempotency-via-conditional-write.md)
- [ADR-002: SQS partial-batch-failure reporting](docs/decisions/002-partial-batch-failure-reporting.md)
- [ADR-003: moto for testing, not LocalStack](docs/decisions/003-moto-over-localstack.md)

## Security, reliability, observability, cost

- [`docs/security.md`](docs/security.md) — least-privilege IAM per function, encryption,
  and the deliberately-unimplemented pieces (no API auth) with reasoning, not silence.
- [`docs/reliability.md`](docs/reliability.md) — retry/DLQ verified against real SQS semantics,
  not assumed.
- [`docs/observability.md`](docs/observability.md) — structured JSON logs, correlation IDs,
  X-Ray, CloudWatch alarms.
- [`docs/cost-analysis.md`](docs/cost-analysis.md) — ~$6–15/month at 100k orders/month, dated
  2026-08-17, assumptions documented.
- [`docs/operations-runbook.md`](docs/operations-runbook.md) — what to do when each alarm fires.

## Repository structure

```
aws-serverless-order-processing/
├── src/handlers/          # validate_order, process_order, notify (real Lambda code)
├── src/common/            # schema validation, structured logging, config
├── tests/unit/            # schema validation logic
├── tests/integration/     # full pipeline against moto-mocked AWS
├── scripts/demo.py        # runnable demo of all 7 required scenarios
├── scripts/load_test.py   # concurrency test with real measured numbers
├── infrastructure/terraform/  # API Gateway, SQS, DynamoDB, SNS, IAM, CloudWatch — never applied
├── sample-data/           # example valid/invalid order payloads
└── docs/                  # requirements, architecture, ADRs, security, reliability,
                            # observability, cost-analysis, deployment, testing,
                            # limitations, operations-runbook, recruiter-guide, interview-questions
```

## Local setup

```bash
pip install -r requirements.txt
pytest tests/ -v
```

## Cloud deployment instructions

```bash
cd infrastructure/terraform
terraform init && terraform fmt -check && terraform validate
terraform plan   # review before apply — provisions real, billed resources
# terraform apply — never run without explicit sign-off
```

Full detail, including what deploying would additionally verify that local testing can't:
[`docs/deployment.md`](docs/deployment.md).

## Testing instructions

```bash
pytest tests/ -v
ruff check src tests scripts
cd infrastructure/terraform && terraform init -backend=false && terraform validate
checkov -d infrastructure/terraform --compact --quiet
```

**Actual recorded output (2026-08-17):**
```
12 passed in 3.29s
ruff: All checks passed!
terraform validate: Success!
checkov: Passed checks: 106, Failed checks: 0, Skipped checks: 18 (all justified)
```

Full coverage breakdown: [`docs/testing.md`](docs/testing.md).

## Demonstration steps

```bash
python scripts/demo.py
```

Runs all 7 required scenarios — valid order, invalid order, duplicate order, processing
failure, retry, dead-letter queue, and the confirmation notification — against the real
handler code, mocked AWS backend, no deployment or cost required.

## Verified output

```
1. VALID ORDER
validate_order -> 202 {"correlation_id": "...", "order_id": "...", "status": "accepted"}
process_order -> batchItemFailures=[]
DynamoDB item -> status=confirmed, total=20.0
notify -> notificationsPublished=1
SNS notification received -> {'order_id': '...', 'total': 20.0, 'status': 'confirmed'}

2. INVALID ORDER
validate_order -> 400
errors: ['customer_id is required and must be a non-empty string',
         'items is required and must be a non-empty list',
         'total must be a positive number']

3. DUPLICATE ORDER
process_order (same order_id sent twice) -> batchItemFailures=[]
DynamoDB items with order_id='demo-duplicate-order': 1 (idempotent — not 2)

4-6. PROCESSING FAILURE -> RETRY -> DEAD-LETTER QUEUE
attempt 1: batchItemFailures=[{'itemIdentifier': '...'}] (not deleted, retried)
attempt 2: batchItemFailures=[{'itemIdentifier': '...'}] (not deleted, retried)
main queue after exceeding maxReceiveCount: 0 message(s) (expected 0)
After maxReceiveCount exceeded: 1 message(s) on the DLQ
```

Load test (`scripts/load_test.py`, 500 requests / 20 concurrent, this developer's laptop,
2026-08-17): **throughput=427.8 req/s, p50=44.34ms, p95=69.68ms**. This measures
`validate_order`'s business logic path only, not a deployed API — see
[`docs/limitations.md`](docs/limitations.md) for exactly what that does and doesn't prove.

## Known limitations

Full, honest list — never deployed, load test scope, `notify`'s missing failure-handling
policy, no IAM policy simulation, order-total validation doesn't model tax/shipping:
[`docs/limitations.md`](docs/limitations.md).

## Future improvements

- Add `on_failure` destination config to the DynamoDB Streams event source mapping (`notify`
  currently has no equivalent to `process_order`'s verified retry/DLQ path).
- Add API authentication (Cognito/JWT or IAM) before any real deployment.
- A real `terraform apply` + invoke test, not just `validate`/Checkov.
- Locust/k6 load test against a deployed endpoint, not the in-process concurrency test.

## Recruiter summary

[`docs/recruiter-guide.md`](docs/recruiter-guide.md)

## Interview talking points

[`docs/interview-questions.md`](docs/interview-questions.md)

## Skills demonstrated

Event-driven serverless architecture · idempotency under at-least-once delivery · SQS
retry/DLQ semantics (verified, not assumed) · least-privilege IAM · Terraform IaC with a real
Checkov security scan and documented trade-offs · structured logging with correlation IDs ·
test-driven development against mocked AWS · honest technical writing (target vs. measured,
documented gaps).
