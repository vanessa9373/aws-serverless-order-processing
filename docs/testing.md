# Testing

## Running everything

Python **3.12** is required, matching the Lambda `python3.12` runtime and Ruff's
`py312` target (local development was verified on Python 3.12.10).

```bash
pip install -r requirements-loadtest.txt   # runtime + test + Locust deps
pip install pip-audit==2.10.1 checkov==3.4.20   # CI-pinned scan tools
python -m pytest tests/ -v
python -m ruff check src tests scripts loadtests
python -m locust -f loadtests/locustfile.py --list
python scripts/smoke_lambda_package.py
python -m pip_audit -r requirements.txt -r requirements-loadtest.txt --strict --progress-spinner off

cd infrastructure/terraform
terraform fmt -check -recursive
terraform init -backend=false -input=false
terraform validate
cd ../bootstrap
terraform fmt -check -recursive
terraform init -backend=false -input=false
terraform validate
cd ../..
checkov -d infrastructure/terraform --compact --quiet
checkov -d infrastructure/bootstrap --compact --quiet
```

All Terraform commands are offline validation only: `-backend=false` prevents remote
state access, and no `terraform plan`, `apply`, `destroy`, `init -migrate-state`, or
AWS credentials are used. `.terraform.lock.hcl` files are kept version-controlled;
local `.terraform/` directories, state, backend config, plans, and crash logs are
gitignored.

Load-test tooling is optional locally (`requirements-loadtest.txt`); Locust-dependent
unit tests skip cleanly when Locust is not installed. List the Locust user
classes with:

```bash
python -m locust -f loadtests/locustfile.py --list
```

Locust is not optional in CI: the `test` job installs
`requirements-loadtest.txt` and sets `FLASHRUSH_REQUIRE_LOCUST=1`, which makes
the Locust test fixture fail instead of skipping if Locust is unavailable.

## CI workflow (`.github/workflows/ci.yml`)

CI runs on pushes and pull requests to `main` with workflow-level
`permissions: contents: read`, no repository/AWS secrets, pinned third-party
action commit SHAs (with version comments), and pip caching:

- **`test` job (Python 3.12):** installs `requirements-loadtest.txt`; runs Ruff
  on `src tests scripts loadtests`; validates Locust profile loading
  (`python -m locust -f loadtests/locustfile.py --list`); runs the offline
  Lambda packaging/import smoke test; runs the full pytest suite; installs
  `pip-audit==2.10.1` and audits `requirements.txt` and
  `requirements-loadtest.txt` with `--strict` (any finding or collection error
  fails the job — there is no `|| true` or exclusions).
- **`terraform` job:** runs only offline checks with Terraform `1.17.3` against
  both `infrastructure/terraform/` and `infrastructure/bootstrap/`:
  `terraform fmt -check -recursive`, `terraform init -backend=false -input=false`,
  `terraform validate`, and Checkov `3.4.20` installed via pinned
  `checkov==3.4.20`. It never runs `terraform plan`, `terraform apply`,
  `terraform destroy`, `terraform init -migrate-state`, or AWS deployment commands
  and requires no AWS credentials. No deployment workflow exists.
- **Dependabot** (`.github/dependabot.yml`): weekly pip, GitHub Actions, and
  Terraform provider update checks for both `infrastructure/terraform/` and
  `infrastructure/bootstrap/` with grouped minor/patch updates per ecosystem
  (majors separate) and a five-PR limit each.
- **Static invariants:** `tests/unit/test_ci_configuration.py` parses the
  workflow and Dependabot config and asserts Python 3.12, pinned action SHAs,
  least-privilege permissions, enforced Locust tests, blocking pinned audit,
  offline-only Terraform steps for both configurations, pinned Checkov,
  dependency pins, and the absence of deployment/secret usage.
  `tests/unit/test_terraform_state_security.py` pins the partial S3 backend and
  S3-native lock, state-bucket security controls, gitignore patterns, account and
  region safeguards, deletion protection, CI/Dependabot deployment isolation,
  environment-specific state keys, and documentation consistency.
  `tests/unit/test_lambda_packaging.py` exercises the packaging/import smoke
  script.

## Actual recorded output (2026-12-31, Phase 8.6 verification)

```text
$ .venv\Scripts\python.exe -m ruff check src tests scripts loadtests
All checks passed!

$ .venv\Scripts\python.exe -m pytest tests/ -q
719 passed, 6477 warnings in 223.56s (0:03:43)

$ .venv\Scripts\python.exe -m locust -f loadtests/locustfile.py --list
Available Users:
    UniquePurchaseUser
    DuplicatePurchaseUser
    OrderStatusPollUser
    AmbiguousTimeoutRecoveryUser

$ .venv\Scripts\python.exe scripts/smoke_lambda_package.py
imported handlers.validate_order.lambda_handler from handlers/validate_order.py
imported handlers.process_order.lambda_handler from handlers/process_order.py
imported handlers.notify.lambda_handler from handlers/notify.py
imported handlers.inventory.lambda_handler from handlers/inventory.py
imported handlers.inventory_admin.lambda_handler from handlers/inventory_admin.py
imported handlers.place_order.lambda_handler from handlers/place_order.py
imported handlers.outbox_publisher.lambda_handler from handlers/outbox_publisher.py
imported handlers.order_status.lambda_handler from handlers/order_status.py
Lambda packaging smoke test passed: 17 files, 8 handlers

$ .venv\Scripts\python.exe -m pip_audit -r requirements.txt -r requirements-loadtest.txt --strict --progress-spinner off
No known vulnerabilities found

$ terraform fmt -check -recursive          -> exit 0 (both configurations)
$ terraform init -backend=false -input=false -> exit 0 (both configurations)
$ terraform validate                       -> Success! The configuration is valid. (both configurations)
$ git diff --check                         -> exit 0

$ .venv\Scripts\python.exe .venv\Scripts\checkov --version
3.4.20
$ .venv\Scripts\python.exe .venv\Scripts\checkov -d infrastructure/terraform --compact --quiet
Passed checks: 262, Failed checks: 0, Skipped checks: 45
$ .venv\Scripts\python.exe .venv\Scripts\checkov -d infrastructure/bootstrap --compact --quiet
Passed checks: 43, Failed checks: 0, Skipped checks: 4
```

All Checkov skips have an inline `# checkov:skip=CKV_ID: reason` comment on
the actual resource (45 application skips plus 4 state-bucket skips) — see
`docs/security.md` for what each one is and why.
No AWS deployment, `terraform plan`, `terraform apply`, `terraform destroy`, or
state migration was performed.

## Warning investigation (Phase 8.4–8.6)

The full suite is run with warnings enabled (no global filters were added to
`pyproject.toml` or the workflow). Results compared with earlier phases:

| Run | Result |
|---|---|
| Phase 8.2.1 | `629 passed, 6242 warnings` |
| Phase 8.3 | `695 passed, 6440 warnings` |
| Phase 8.4 (final run) | `703 passed, 6465 warnings` |
| Phase 8.5 (final run) | `708 passed, 6449 warnings` (`202.77s`; an earlier Phase 8.5 run recorded `708 passed, 6471 warnings` in `132.86s`) |
| Phase 8.6 (final run) | `719 passed, 6477 warnings` (`223.56s`) |

All observed warnings are **third-party `DeprecationWarning`s** (recorded
warning breakdown from the final Phase 8.6 run):

- `.venv/Lib/site-packages/botocore/auth.py:424` — 6,475 occurrences.
  `datetime.datetime.utcnow()` is deprecated (botocore 1.35.99). Emitted
  repeatedly by integration tests that sign moto-mocked AWS requests; this
  dominates the warning count.
- `.venv/Lib/site-packages/locust/user/users.py:35` — 1 occurrence, and
  `.venv/Lib/site-packages/locust/contrib/fasthttp.py:30` — 1 occurrence:
  `geventhttpclient.useragent.ConnectionError` deprecation (Locust 2.48.0),
  emitted when the Locust modules are imported.

Counts vary slightly between full-suite runs (an earlier Phase 8.4 full run
recorded `703 passed, 6455 warnings`: 6,453 botocore + 2 Locust; the Phase 8.4
final run recorded 6,463 botocore + 2 Locust; the earlier Phase 8.5 run recorded
6,469 botocore + 2 Locust; the final Phase 8.5 run recorded 6,447 botocore + 2
Locust) because integration tests issue a slightly different
number of signed AWS client calls; every recorded warning came from these three
third-party locations.

No `PendingDeprecationWarning`, `RuntimeWarning`, or project-generated warnings
were observed in the recorded summaries. Project-owned warnings were fixed in
earlier phases; none remain to fix here. The `DeprecationWarning`s originate
in installed dependencies (not project code), so they are recorded as
dependency-maintenance items in `docs/limitations.md`; warnings are not
globally suppressed.

## Dependency audit scope

- Project requirements audit (`pip-audit -r requirements.txt -r
  requirements-loadtest.txt --strict`): **clean** (2026-12-31), and blocking in
  CI.
- Checkov `3.4.20` (CI/local scanning tool) has unresolved transitive tooling
  advisories when auditing the full local environment (`asteval==1.0.6`,
  `ecdsa==0.19.2`, `orjson==3.13.0`). They are not in project requirements or
  the Lambda package, cannot be fixed by a compatible upgrade today, and are
  documented in `docs/security.md` and `docs/limitations.md` without broad
  exclusions.

## What's covered

| Area | Key test files | What's verified |
|---|---|---|
| Legacy pipeline | `tests/unit/test_schema.py`, `tests/integration/test_pipeline.py` | Legacy `validate_order` validation, SQS queueing, idempotent `process_order`, notification, and retry-to-DLQ redrive remain intact. |
| Auth helpers | `tests/unit/test_auth.py` | Verified-subject extraction only from `requestContext.authorizer.jwt.claims.sub`; rejection of missing/malformed/padded/overlong/control-character values; no body/header trust; safe errors. |
| Terraform security | `tests/unit/test_terraform_security.py` | Static assertions for Cognito pool public client/resource-server scopes, JWT authorizer, per-route JWT+scope, removed legacy route/permission, read/admin inventory IAM split, admin no-route/no-invoke, X-Ray permissions for every actively traced Lambda, configurable throttling, WAF limitation comment. |
| Terraform state/deployment safeguards | `tests/unit/test_terraform_state_security.py` | Partial S3 backend (`encrypt = true`, `use_lockfile = true`, no hardcoded bucket/key/region/credentials, no DynamoDB lock table), safe `backend.hcl.example` plus per-environment (`dev`/`staging`/`production`) backend key templates, separate bootstrap state bucket controls (prevent_destroy/force_destroy, BucketOwnerEnforced, public-access block, versioning, SSE, HTTPS-only policy, lifecycle), generated per-environment least-privilege IAM policy documents with exact state-object (`GetObject`/`PutObject`, no `DeleteObject`), `.tflock` lock-object (`GetObject`/`PutObject`/`DeleteObject`), and exact-path `s3:prefix` `ListBucket` scopes, no cross-environment access or wildcard actions (not attached), lockfile tracking, `.gitignore` patterns and tracked-file check, required `expected_aws_account_id` + `allowed_account_ids` + no embedded credentials, `us-east-1` default/validated environment, DynamoDB/Cognito deletion protection + PITR, SQS retention preservation, CI/Dependabot no-deploy isolation, environment state keys, and Phase 8.6 documentation consistency. |
| Terraform notifications/alerts | `tests/unit/test_terraform_notifications.py` | Dedicated encrypted `order-operations-alerts` SNS topic separate from customer notifications; all 14 CloudWatch alarms action only the ops topic; no customer PII strings in alarm config; optional ops email subscription guarded on trimmed non-empty address with manual-confirmation/empty-default documentation; standard SSE-SQS `notification_dlq` with 14-day retention and tags; notify IAM publishes only to customer topic and sends only to notification DLQ; event source mapping uses `ReportBatchItemFailures`, 5 retries, 3600s max record age, bisect, and `on_failure` destination. |
| Terraform observability | `tests/unit/test_terraform_observability.py` | Per-environment dashboard exists with environment-named `dashboard_name` and output; required sections A–G and metrics present (all 8 Lambdas incl. per-function concurrent executions, 4 SQS queues + DLQ depth, 4 DynamoDB tables, both streams' `IteratorAge`, all business metrics); dashboard/alarm metric references resolve to existing Terraform resources; all 14 alarms preserve the existing 10, add the 4 missing-coverage alarms with configurable validated thresholds, have unique metric signatures, and publish only to the ops topic; access-log 429 metric filter pattern validates against a sample event matching `api_gateway.tf`'s JSON format with only `Environment`; no customer/order identifiers in metric dimensions; no accidental public resources. |
| Business metrics / EMF | `tests/unit/test_metrics.py`, `tests/integration/test_business_metrics.py` | EMF payload namespace, timestamp, metric definition/unit, `Environment` and optional bounded `Outcome` dimensions, defaults, validation of metric names/units/outcomes/values (including non-finite), no customer/order identifiers, config accessors; `place_order` emits `OrdersSubmitted`/`DuplicateOrderReplays`/`IdempotencyConflicts` on 202/200/409 and emits nothing on validation/auth failures; `process_order` emits `OrdersConfirmed` and `OrderRejections` (`out_of_stock`/`price_changed`), deduplicates already-finalized/legacy replays, emits nothing on retryable failures, and produces an EMF line with no PII/IDs. |
| Stuck-order detection | `tests/unit/test_check_stuck_orders.py` | Paginated filtered DynamoDB scans, age thresholds/boundary handling, invalid item/ID handling, bounded samples without payload data, pending/queued counts and projections, DLQ depth parsing, combined findings/thresholds, count-only metric payloads with only `Environment`, `PutMetricData` publish calls, default table/queue resolution and read-only behavior, `--publish-metrics`/`--fail-on-findings` flags, negative threshold rejection, and error output that reports only exception type without leaking identifiers. |
| Flash order intake | `tests/integration/test_place_order.py`, `tests/unit/test_place_order_validation.py`, `tests/unit/test_pricing.py`, `tests/unit/test_flash_schema.py` | Verified identity, rejected body `customer_id`, customer-scoped `v1:<sha256>` idempotency keys, derived-key replay/conflict, server-side Decimal pricing, price-change rollback, transactional outbox, legacy-record rejection, response contracts. |
| Order status | `tests/integration/test_order_status.py` | JWT auth, owner-only allowlisted response, identical `404` for unknown/non-owned/legacy-unowned orders, consistent reads, `Cache-Control: no-store`, error handling. |
| Inventory | `tests/integration/test_inventory.py`, `tests/unit/test_inventory_validation.py` | Admin creation/conflict handling, read-only `GET` handler, direct-only admin rejection of API-shaped events, read/admin separation. |
| Flash processing/outbox/notify | `tests/integration/test_process_order_flash.py`, `test_outbox_publisher.py`, `test_notify.py`, `test_flash_tables.py`, `tests/unit/test_replay_outbox.py` | Outbox publisher delivery/partial failure/DLQ, atomic inventory reservation and terminal rejection, legacy/flash notification filtering, SNS publish failure and malformed-record `batchItemFailures` checkpoints using `dynamodb.SequenceNumber`, stop-at-first-failure preserving earlier publishes, retry from failed record, irrelevant events ignored without creating an SNS client, missing-sequence failure, replay tooling, table schema. |
| Local harness/Locust | `tests/integration/test_local_harness.py`, `tests/unit/test_locustfile.py` | Harness lifecycle, local synthetic JWT auth (missing/malformed-auth 401s, multiple customers, cross-customer owner-only 404s), admin seeding, concurrency invariants, fault injection, Locust scenarios sending synthetic bearer auth and no body `customer_id`. |
| Documentation consistency | `tests/unit/test_documentation.py` | All relative Markdown links in root docs and `docs/**/*.md` resolve; `docs/cost-analysis.md` records the checked date, proposed `ap-south-1` assumption, excluded Free Tier, official source URLs, rates, and required sections; live routes/topology and removed legacy framing are consistent across README/architecture/requirements/recruiter docs; stale `$7–19/month` claim is absent from public docs; load-test caveats (Moto-only, HTTP requests vs order rate, eventual completion, client failures, DB invariants) remain documented. |
| CI/configuration | `tests/unit/test_ci_configuration.py`, `tests/unit/test_lambda_packaging.py` | Workflow triggers/permissions, full-SHA pinned actions with version comments, persisted-credential disabling, Python 3.12 + pip cache, Locust-required env, Ruff/Locust/smoke/pytest commands, pinned blocking `pip-audit` with no `|| true`, offline Terraform fmt/init/validate and pinned Checkov 3.4.20, no AWS credentials/plan/apply, Dependabot ecosystems/directories/schedules/grouping/PR limits, exact requirement pins and Ruff `py312`; Lambda package zip-root structure and import of all 8 configured handlers. |

## What's not covered

- **CI has not run on GitHub-hosted runners yet** — no commit or push was
  performed; the workflow was validated via local equivalent commands and
  static configuration tests only.
- **No real AWS deployment test** — moto mocks the API surface, not real
  Cognito token issuance/validation, API Gateway JWT authorizer enforcement,
  IAM permission enforcement, service quotas, or actual Lambda
  cold-start/invocation behavior. The packaging smoke test verifies zip
  structure and handler imports offline, not live packaging/invocation. See
  `docs/deployment.md`.
- **No live observability verification** — Terraform static tests validate dashboard
  structure/names/metric references/dimensions, all 14 alarms and their ops-only routing,
  configurable thresholds, and the 429 metric filter pattern against a synthetic access-log
  sample matching the declared format. They do not render the dashboard in CloudWatch,
  ingest real EMF events, evaluate live alarms, run the access-log metric filter against real
  API Gateway logs, or observe SNS/email delivery. Business metrics are tested as emitted
  stdout JSON and through moto-backed handlers; `scripts/check_stuck_orders.py` is tested
  with fake DynamoDB/SQS/CloudWatch clients and has not scanned a live deployed account.
  No scheduler is created or tested for the stuck-order script, and no dashboard/EMF/metric
  filter results have been produced from AWS. See `docs/observability.md` and
  `docs/limitations.md`.
- **No IAM policy simulation** (e.g., `aws iam simulate-principal-policy`)
  confirming each role's least-privilege policy grants exactly what it claims
  to and nothing more — verified by reading `infrastructure/terraform/iam.tf`
  and static tests, not by an AWS policy simulation.
- **No live WAF or deployed throttling test** — native HTTP API throttling is
  configured in Terraform and asserted statically; WAF is not deployed because
  HTTP APIs do not support direct WAF association.
- **No live DynamoDB Streams retry/on-failure, SNS delivery, or email
  confirmation test** — `notify` partial-batch failure/retry/checkpoint behavior
  is verified locally and against moto-mocked SNS, while the event source
  mapping retry/on-failure configuration, `notification_dlq`, and optional ops
  email subscription are asserted statically/validated in Terraform. The
  project has never been deployed, so managed Lambda/SNS/SQS/email delivery is
  not verified in a live account. Notification delivery is at-least-once,
  never exactly-once.
- **Local load numbers are not AWS capacity** — see `docs/load-testing.md`
  and `docs/limitations.md` for the local Moto-harness-only measurements.
