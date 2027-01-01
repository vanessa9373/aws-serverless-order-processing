# FlashRush — AWS Serverless Order Processing

FlashRush is a serverless flash-sale order-processing system that stays correct under
retries, isolates failures instead of losing them, and tells you when it can't process
something — not just a happy-path demo.

**Status: implemented and locally verified; never deployed to AWS.** The Terraform defines
Cognito/JWT-authenticated FlashRush API routes (`POST /sales/{sale_id}/orders`,
`GET /orders/{order_id}`, `GET /sales/{sale_id}/inventory`) backed by a transactional
DynamoDB outbox, SQS order processing with an atomic inventory reservation, DynamoDB
Streams notifications with partial-batch failure handling and a `notification_dlq`,
separate operational alerting, a per-environment CloudWatch dashboard with EMF business
metrics, and stuck-order detection. Phase 8.6 adds Terraform state and deployment
safeguards: a partial S3 remote backend (`encrypt = true`, `use_lockfile = true`), a
separate offline-validated bootstrap configuration for the protected state bucket, an
explicit required AWS account ID guard (`allowed_account_ids`), deletion protection on
persistent resources, a hardened `.gitignore`, and read-only CI that validates both
Terraform configurations offline. The legacy public `POST /orders` route was removed;
the legacy `validate_order` path remains internal for regression coverage only. All tests
run against moto-mocked AWS or the local Moto harness; the Terraform is
`fmt`/`validate`/Checkov-clean. **No `terraform plan`, `apply`, `destroy`, or state
migration has been run, and the remote state bucket does not exist** — current state
remains local; see [`docs/deployment.md`](docs/deployment.md) and
[`docs/limitations.md`](docs/limitations.md) for exactly what that does and doesn't mean.

[![CI](https://github.com/vanessa9373/aws-serverless-order-processing/actions/workflows/ci.yml/badge.svg)](https://github.com/vanessa9373/aws-serverless-order-processing/actions/workflows/ci.yml)

---

## Business problem

During a flash sale, order intake has to survive retries without double-processing, reserve
limited inventory atomically without overselling, isolate a genuinely broken order instead of
blocking every other order behind it, and give operations a clear signal (and a place to look)
when something needs a human. Full breakdown: [`docs/requirements.md`](docs/requirements.md).

## Architecture

```
Client ──HTTPS + Cognito JWT──▶ API Gateway HTTP API (JWT authorizer + route scopes)
                                  ├─ POST /sales/{sale_id}/orders ─▶ place_order Lambda
                                  ├─ GET  /orders/{order_id}      ─▶ order_status Lambda
                                  └─ GET  /sales/{sale_id}/inventory ─▶ inventory Lambda (read-only)

place_order ──single DynamoDB TransactWriteItems──▶ orders (queued) + idempotency + outbox (PENDING)
                                                        │
                                       DynamoDB Streams │ (orders + outbox, NEW_AND_OLD_IMAGES / NEW_IMAGE)
                                                        ▼
                                      outbox_publisher Lambda ──▶ SQS orders_queue (+ orders_dlq)
                                                        │                │ batch, ReportBatchItemFailures
                                                        │                ▼
                                                        │       process_order Lambda
                                                        │       atomic txn: inventory available--/reserved++
                                                        │       + order queued→confirmed or terminal rejection
                                                        │                │
                                                        │                └── DynamoDB Streams MODIFY
                                                        ▼                                 │
                                      outbox_publisher_dlq (on-failure)                   ▼
                                                                                notify Lambda ──▶ SNS order-notifications
                                                                                (confirmed only; failures ──▶ notification_dlq)

CloudWatch alarms (14) ──▶ SNS order-operations-alerts (separate from customer notifications; optional ops email)
```

Full diagrams (sequence, failure path, trust boundary): [`docs/architecture.md`](docs/architecture.md).
Local load testing (Moto harness + Locust): [`docs/load-testing.md`](docs/load-testing.md).

## Major design decisions

- [ADR-001: Idempotency via DynamoDB conditional writes](docs/decisions/001-idempotency-via-conditional-write.md)
- [ADR-002: SQS partial-batch-failure reporting](docs/decisions/002-partial-batch-failure-reporting.md)
- [ADR-003: moto for testing, not LocalStack](docs/decisions/003-moto-over-localstack.md)
- [ADR-004: Transactional outbox for flash-sale order intake](docs/decisions/004-transactional-outbox.md)
- [ADR-005: Cognito JWT authentication and owner-scoped API access](docs/decisions/005-api-authentication-and-authorization.md)
- [ADR-006: Notification failure handling and separate operational alerting](docs/decisions/006-notification-reliability-and-alert-separation.md)

## Security, reliability, observability, cost

- [`docs/security.md`](docs/security.md) — Cognito JWT authentication with per-route scopes,
  verified customer identity, owner-only order status, customer-scoped idempotency,
  read/admin inventory separation, least-privilege IAM per function, encryption, separated
  operational alerts/notification DLQ, Terraform state/deployment safeguards (S3 backend
  design, bucket controls, account/region guards, deletion protection, CI isolation), and
  remaining limitations (such as no WAF on HTTP API) with reasoning, not silence.
- [`docs/deployment.md`](docs/deployment.md) — local state status, future S3 remote-state
  bootstrap and safe migration procedure, account/region requirements, deletion-protection
  replacement review, mandatory billing budget/spending alerts before paid resources, and
  future deployment approval requirements.
- [`docs/decisions/005-api-authentication-and-authorization.md`](docs/decisions/005-api-authentication-and-authorization.md)
  — ADR for the Phase 8.1 API security model.
- [`docs/decisions/006-notification-reliability-and-alert-separation.md`](docs/decisions/006-notification-reliability-and-alert-separation.md)
  — ADR for Phase 8.2 notification failure handling, at-least-once delivery, `notification_dlq`,
  and the dedicated `order-operations-alerts` SNS topic.
- [`docs/reliability.md`](docs/reliability.md) — retry/DLQ verified against real SQS semantics
  and notification partial-failure/retry checkpoint behavior.
- [`docs/observability.md`](docs/observability.md) — structured JSON logs, correlation IDs,
  X-Ray, per-environment CloudWatch dashboard, EMF business metrics (bounded dimensions, no
  customer PII), API Gateway 429 metric filter, 14 CloudWatch alarms, and stuck-order
  detection with its limitations.
- [`docs/cost-analysis.md`](docs/cost-analysis.md) — transparent `ap-south-1` (proposed
  region assumption) monthly estimates for three scenarios, checked 2026-12-31 against
  official AWS list prices, with Free Tier explicitly excluded and formulas documented.
- [`docs/operations-runbook.md`](docs/operations-runbook.md) — what to do when each alarm fires.

## Repository structure

```
aws-serverless-order-processing/
├── src/handlers/          # API and pipeline Lambda handlers (place_order, order_status,
│                          # inventory, inventory_admin, outbox_publisher, validate_order,
│                          # process_order, notify)
├── src/common/            # schema validation, structured logging, config, auth, metrics, pricing
├── tests/unit/            # unit, auth, metrics, Terraform static, docs and CI config tests
├── tests/integration/     # handlers and pipeline against moto-mocked AWS + local harness tests
├── scripts/local_api_server.py    # loopback Moto harness for local API/Locust testing
├── scripts/load_test.py           # legacy validate_order in-process concurrency micro-benchmark
├── scripts/seed_inventory.py      # seed sale inventory through inventory_admin (no reset)
├── scripts/verify_inventory.py    # verify inventory/order/idempotency invariants
├── scripts/check_stuck_orders.py  # read-only stuck-order scan; optional count-only metrics
├── scripts/replay_outbox.py       # dry-run-first PENDING outbox replay
├── scripts/smoke_lambda_package.py        # offline Lambda zip/import packaging smoke test
├── scripts/demo.py        # runnable legacy-pipeline demo of the original scenarios
├── loadtests/locustfile.py        # local-only Locust scenarios A/B/C/D and JSON summaries
├── results/               # historical local-only load-test artifacts (gitignored; preserved)
├── infrastructure/terraform/  # application Terraform: API Gateway, Cognito, SQS, DynamoDB, SNS, IAM, CloudWatch,
│                              # partial S3 backend config, backend.hcl.example — never applied
├── infrastructure/bootstrap/  # separate offline-validated protected S3 state bucket + per-environment state IAM policies — never applied
├── sample-data/           # example valid/invalid order payloads
└── docs/                  # requirements, architecture, ADRs, security, reliability, load-testing,
                            # observability, cost-analysis, deployment, testing, limitations,
                            # operations-runbook, recruiter-guide, interview-questions
```

## Local setup

Python **3.12** is required (it matches the `python3.12` Lambda runtime; local
development was verified on Python 3.12.10).

```bash
pip install -r requirements.txt           # runtime + test dependencies
pip install -r requirements-loadtest.txt  # optional Locust profiles (includes requirements.txt)
pytest tests/ -v
python -m ruff check src tests scripts loadtests
```

## Cloud deployment instructions (not executed)

The state bucket does not exist and no deployment has run. Offline validation is safe
and credential-free:

```bash
cd infrastructure/terraform
terraform fmt -check -recursive
terraform init -backend=false -input=false
terraform validate
cd ../bootstrap
terraform fmt -check -recursive
terraform init -backend=false -input=false
terraform validate
```

Before any future paid deployment, read [`docs/deployment.md`](docs/deployment.md):
configure an AWS billing budget and spending alerts (none exists in Terraform today),
set `expected_aws_account_id` (required `allowed_account_ids` guard), `environment`
(`dev`/`staging`/`production`), and `aws_region` explicitly (default `us-east-1`;
`ap-south-1` is only a proposed cost-model assumption pending confirmation), review and
apply the separate bootstrap configuration for the protected S3 state bucket, create an
untracked `backend.hcl` from `backend.hcl.example` with an environment-specific key,
and obtain explicit human approval before any plan/apply. No `terraform plan`, `apply`,
`destroy`, or state migration is run by this repository or CI.

Full detail, including state bootstrap/migration, deletion protections, billing
requirements, approval rules, and what deploying would additionally verify that local
testing can't: [`docs/deployment.md`](docs/deployment.md).

## Testing instructions

```bash
pip install -r requirements-loadtest.txt
pip install pip-audit==2.10.1 checkov==3.4.20   # CI-pinned scan tools
python -m pytest tests/ -v
python -m ruff check src tests scripts loadtests
python -m locust -f loadtests/locustfile.py --list
python scripts/smoke_lambda_package.py
python -m pip_audit -r requirements.txt -r requirements-loadtest.txt --strict --progress-spinner off
cd infrastructure/terraform && terraform fmt -check -recursive && terraform init -backend=false -input=false && terraform validate
cd ../bootstrap && terraform fmt -check -recursive && terraform init -backend=false -input=false && terraform validate
cd ../.. && checkov -d infrastructure/terraform --compact --quiet && checkov -d infrastructure/bootstrap --compact --quiet
```

**Actual recorded output (2026-12-31, Phase 8.6 validation):**
```
719 passed, 6477 warnings in 223.56s (0:03:43)
ruff: All checks passed!
locust --list: 4 user classes listed
packaging/import smoke test: 17 files, 8 handlers imported from the built zip
pip-audit (requirements.txt + requirements-loadtest.txt): No known vulnerabilities found
terraform fmt/init -backend=false/validate (application + bootstrap): exit 0 / Success! The configuration is valid.
checkov 3.4.20 (application): Passed checks: 262, Failed checks: 0, Skipped checks: 45 (all justified)
checkov 3.4.20 (bootstrap): Passed checks: 43, Failed checks: 0, Skipped checks: 4 (all justified)
```

The 6,477 warnings are third-party `DeprecationWarning`s from botocore (6,475)
and Locust (2) (no project-generated warnings; counts vary slightly between runs); see
[`docs/testing.md`](docs/testing.md) and [`docs/limitations.md`](docs/limitations.md).

## CI and dependency maintenance

GitHub Actions CI (`.github/workflows/ci.yml`) runs on pushes and pull requests
to `main` with workflow-level `permissions: contents: read`, no AWS credentials,
pinned action SHAs and pip caching:

- The Python **3.12** `test` job installs runtime + test + Locust dependencies
  from `requirements-loadtest.txt` (`FLASHRUSH_REQUIRE_LOCUST=1` makes missing
  Locust a failure instead of a skipped test), runs Ruff over `src tests scripts
  loadtests`, validates the Locust profiles (`python -m locust -f
  loadtests/locustfile.py --list`), runs the offline Lambda packaging/import
  smoke test (`scripts/smoke_lambda_package.py`), runs the full pytest suite,
  and runs pinned `pip-audit==2.10.1` against `requirements.txt` and
  `requirements-loadtest.txt` with `--strict` — findings fail the workflow (no
  `|| true`). The full pytest run includes `tests/unit/test_documentation.py`,
  an offline check that repository documentation links/references resolve and
  that key architecture/cost claims match the implemented system.
- The `terraform` job performs only offline validation of both
  `infrastructure/terraform/` and `infrastructure/bootstrap/`: `terraform fmt
  -check -recursive`, `terraform init -backend=false -input=false`, `terraform
  validate`, and Checkov 3.4.20 (`pip install checkov==3.4.20`). It never runs
  `terraform plan`/`apply`/`destroy`/`init -migrate-state` or AWS deployment
  commands, and no deployment workflow exists; Dependabot and fork PRs cannot
  deploy or access deployment credentials.
- `.github/dependabot.yml` checks pip, GitHub Actions, and Terraform providers
  in both `infrastructure/terraform/` and `infrastructure/bootstrap/` weekly,
  grouping minor/patch updates for Python, Terraform, and GitHub Actions
  to reduce PR noise; major updates remain separate for review.
- Dependency audit scope, Checkov's unresolved transitive tooling advisories,
  and third-party warning limitations are documented in
  [`docs/security.md`](docs/security.md), [`docs/testing.md`](docs/testing.md),
  and [`docs/limitations.md`](docs/limitations.md).

Full coverage breakdown: [`docs/testing.md`](docs/testing.md).

## Demonstration steps

```bash
python scripts/demo.py
```

Runs the original 7 scenarios — valid order, invalid order, duplicate order, processing
failure, retry, dead-letter queue, and the confirmation notification — against the real
legacy handler code and a mocked AWS backend, with no deployment or cost required. The demo
uses the legacy internal `validate_order` path (the public legacy route is removed); for the
current FlashRush API/outbox/inventory path use the local harness in
[`docs/load-testing.md`](docs/load-testing.md).

## Verified output

```
1. VALID ORDER
validate_order -> 202 {"correlation_id": "...", "order_id": "...", "status": "accepted"}
process_order -> batchItemFailures=[]
DynamoDB item -> status=confirmed, total=20.0
notify -> batchItemFailures=[]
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

Legacy micro-benchmark (`scripts/load_test.py`, 500 requests / 20 concurrent, developer's
laptop, 2026-08-17): **throughput=427.8 req/s, p50=44.34ms, p95=69.68ms**. It measures
`validate_order`'s in-process business logic only, not a deployed API or the current
FlashRush pipeline. The current local Moto-harness/Locust results (2026-12-28 to
2026-12-29) are preserved in `results/` and explained in
[`docs/load-testing.md`](docs/load-testing.md): client HTTP failures, async completion,
same-key recovery, and final inventory/order verification are reported separately, and
none of the local measurements are AWS capacity numbers.

## Known limitations

Full, honest list — never deployed, load test scope, notification delivery is at-least-once
(duplicates possible; consumers must deduplicate by `order_id`), managed Streams
retry/on-failure delivery and email confirmation are not live-AWS verified, ops email is
optional and unconfirmed by default, dashboard/EMF/metric-filter/stuck-order monitoring is
not live-AWS verified and SQS age is not complete stuck-order detection, no IAM policy
simulation, order-total validation doesn't model tax/shipping, current Terraform state
uses local state with no remote bucket deployed (bootstrap config offline-validated only), no AWS
Budgets/billing alarms/Cost Anomaly Detection or deployment workflow is implemented,
account guard only applies at plan/apply with real credentials, and CI/dependency
limitations (Checkov transitive tooling advisories, third-party warnings, no full
transitive lockfile): [`docs/limitations.md`](docs/limitations.md).

## Future improvements

- Configure a billing budget with spending alerts (and billing alarm/Cost Anomaly
  Detection), then apply the reviewed `infrastructure/bootstrap/` state bucket and migrate
  state only after explicit approval; add a protected future deployment workflow with
  approval gates and short-lived OIDC credentials (none exists today).
- Deploy once to verify Cognito/JWT/IAM, Lambda packaging, DynamoDB Streams retry/on-failure
  delivery to `notification_dlq`, SNS delivery, and ops email subscription confirmation.
- Add a confirmed paging/on-call subscriber and automated notification-DLQ recovery tooling.
- Add CloudFront+WAF (or migrate to REST API with WAF) for managed WAF rules, since AWS WAF
  cannot be attached directly to an API Gateway HTTP API; HTTP API route throttling is
  configured today.
- Set an HTTPS Cognito OAuth callback URL before any non-local deployment (the default is a
  localhost development placeholder).
- Run a load test against a deployed endpoint (the current Locust scenarios run only against
  the local Moto harness), and validate live AWS throughput/capacity and cost.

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
