# Known Limitations

Read this before trusting any claim in the README — it's the honest counterweight to it.

## Never deployed

No AWS account has run this Terraform. `terraform validate`, offline `terraform init
-backend=false -input=false`, `fmt`, and Checkov 3.4.20 are all verified for both
`infrastructure/terraform/` and `infrastructure/bootstrap/` (`docs/testing.md`);
an actual `terraform apply` succeeding — correct IAM trust policy, correct Lambda packaging,
service quotas, region availability — is unverified. No `terraform plan`, `apply`,
`destroy`, or state migration has been run. The Lambda package shape and all 8
configured `handler` paths are now checked offline by `scripts/smoke_lambda_package.py`
(zipping `src/` contents at the zip root as `data.archive_file.lambda_package` does and
importing every handler), but a real deploy-and-invoke check has not been performed.

## Terraform state, infrastructure protection, and deployment safeguards (Phase 8.6)

- **Remote state backend is configured but not deployed.** The application Terraform
  now declares a partial S3 remote backend (`encrypt = true`,
  `use_lockfile = true`), but **no state bucket exists**, no remote backend has been
  initialized, and no `terraform init -migrate-state` was run. Current effective
  state architecture is local state; no state file is committed. The separate
  `infrastructure/bootstrap/` configuration (which defines the protected S3 state
  bucket and per-environment least-privilege IAM policies) has only been
  format/init/validate/Checkov tested offline and never applied. Its state bucket
  protections, versioning, TLS-only policy, lifecycle expiry, and S3-native lockfiles
  are **not live-tested**.
- **State bucket limitations.** Checkov findings for S3 server access logging,
  cross-region replication, customer-managed KMS CMK, and event notifications are
  skipped with inline reasons: SSE-S3 (`AES256`) encrypts at rest without a CMK fee,
  replication/logging would add separate buckets/costs without a documented
  requirement, and no event consumer exists. The bootstrap configuration creates
  separate per-environment state policies scoped to each environment's exact state
  object (`GetObject`/`PutObject`, no `DeleteObject`), exact `.tflock` lock object
  (`GetObject`/`PutObject`/`DeleteObject`), and exact-path `s3:prefix`
  `ListBucket`, but does not attach them; attachment to a principal and correct
  environment choice are operator actions outside Terraform that this repository
  cannot verify. The
  backend key is read during `terraform init` before variables are evaluated, so
  Terraform cannot mechanically enforce that the backend key matches
  `var.environment`; per-environment `.example` templates and operator review are
  required (see `docs/deployment.md`). The bucket has `force_destroy = false` and
  `prevent_destroy = true`; the bootstrap state-access IAM policies are replaceable
  resources without `prevent_destroy`. A sufficiently privileged IAM principal can
  still modify or delete bucket objects/state; `prevent_destroy` only guards
  Terraform destroys and can be removed by a reviewed code change.
- **Account/region guards are not deployment approval.** `allowed_account_ids` is
  enforced by the AWS provider only when planning/applying with real credentials;
  offline `terraform validate` does not prove account identity, and a caller who
  supplies the wrong expected account ID cannot be protected from themselves. No
  deployment acknowledgement variable was added because it would provide false
  confidence; no automated approval workflow exists. `aws_region` remains
  `us-east-1`; `ap-south-1` is still only a proposed cost-model assumption pending
  confirmation.
- **Deletion protection limits.** DynamoDB `deletion_protection_enabled`, Cognito
  `deletion_protection = "ACTIVE"`, and `prevent_destroy` on the four tables, the
  Cognito user pool, and the state bucket are configured but not applied. They block
  accidental Terraform/AWS deletion but are not immutable backups: PITR remains the
  recovery control for DynamoDB, and intentional replacement requires the reviewed
  removal procedure in `docs/deployment.md`. Disposable resources (SQS queues,
  Lambda, API Gateway, IAM roles, SNS, log groups, alarms) are intentionally not
  `prevent_destroy`-protected; SQS retention (4-day orders queue, 14-day DLQs) is
  preserved.
- **Billing safeguards are missing.** No AWS Budgets resource, CloudWatch billing
  alarm, or Cost Anomaly Detection is implemented in Terraform. AWS cost-allocation
  tag activation for the configured `Environment` tag is an account-level manual
  step and not automated. Deployment documentation requires a billing budget and
  spending alerts before creating paid resources, but those are external controls;
  the cost model is an estimate, not a guarantee, and logs, retries, polling, data
  transfer, monitoring, and future state-bucket S3 usage can exceed it. No email
  addresses or account details are invented.
- **No deployment workflow exists.** CI remains read-only offline validation of
  application and bootstrap Terraform with no AWS credentials, secret references,
  plan/apply/destroy, or migration. Dependabot cannot deploy, fork PRs have no
  deployment credentials to access, and `pull_request_target`/`workflow_dispatch`
  are not used. A future deployment workflow must add protected environment
  approvals, OIDC/short-lived least-privilege credentials, and no secrets exposed to
  untrusted PRs; this phase intentionally created none.
- **Local bootstrap lockfile and state.** `infrastructure/bootstrap/.terraform.lock.hcl`
  is generated and version-trackable like the application lockfile; a future
  bootstrap application would create local `terraform.tfstate`/backup files that
  `.gitignore` protects and that must be backed up encrypted outside the repository
  until a separate bootstrap migration decision.
- **CI not yet run remotely.** The workflow with the new bootstrap validation steps
  has been exercised only with local equivalent commands and static tests; no
  commit/push has been performed.

## Load testing is local-only and narrow

Two local load tools exist, and neither measures AWS capacity:

- `scripts/load_test.py` measures legacy `validate_order` business logic (schema validation
  + SQS send) under up to 20 concurrent Python threads against a moto-mocked queue, in a
  single process. The recorded 2026-08-17 result (500 requests, 20 concurrent, 427.8 req/s,
  p50=44ms, p95=70ms on this developer's laptop) is a local micro-benchmark only.
- `scripts/local_api_server.py` (Moto local API harness) plus `loadtests/locustfile.py`
  exercise the Phase 7/8.1 customer-facing flows — unique purchase, duplicate replay,
  ambiguous-timeout retry, and status polling — using local synthetic bearer auth
  (`Authorization: Bearer local:<subject>`), customer-scoped idempotency, and owner-only
  status reads. Results are recorded in `docs/load-testing.md` and `results/`.

Neither tool measures:
- API Gateway → Lambda cold starts or concurrency scaling behavior
- Network latency or real Cognito token issuance/JWT validation cost
- Real SQS/DynamoDB throughput limits, throttling behavior, or service quotas
- Deployed IAM enforcement or local harness scope restriction (local tokens are always
  granted all three scopes; the route-to-scope mapping is checked before dispatch and
  pinned by Terraform static tests)

## Notification delivery and operational alerting (Phase 8.2)

- **At-least-once, never exactly-once.** Confirmed-order notifications can be duplicated by
  DynamoDB Streams redelivery, Lambda retries from a failed `SequenceNumber` checkpoint, or
  SNS's own at-least-once delivery. Downstream consumers must deduplicate by `order_id`
  (for example, treating the first confirmed notification for an order as authoritative).
  The system does not claim exactly-once notification delivery.
- **Notification retry/DLQ is configured and locally tested, not live-AWS verified.**
  `handlers.notify` returns DynamoDB Streams partial-batch failures using
  `dynamodb.SequenceNumber` as `itemIdentifier`, stops at the first failure, preserves earlier
  successful publishes, and fails loudly when a failure has no sequence number.
  `tests/integration/test_notify.py` covers publish failures, malformed records, retries,
  and irrelevant events against moto/local simulation. Terraform statically configures the
  event source mapping with `ReportBatchItemFailures`, 5 retry attempts, 3600-second max
  record age, batch bisect on function error, an `on_failure` destination of `notification_dlq`,
  and least-privilege IAM (pinned by `tests/unit/test_terraform_notifications.py`). Actual
  managed Lambda event-source-mapping retries/on-failure delivery to SQS have not been
  observed in a deployed AWS account. On-failure destination records contain
  invocation/stream metadata rather than the original order payload, and there is no
  automated notification replay script — recovery is manual per the operations runbook.
- **Operational alert email is optional and unconfirmed by default.** All CloudWatch alarms
  publish only to the dedicated encrypted `order-operations-alerts` SNS topic, separate from
  customer notifications; alarm metadata contains no customer PII. `alarm_notification_email`
  defaults to `""` (or whitespace), in which case Terraform creates no email subscription and
  no email is sent — alarms only publish to the topic. If an address is configured, AWS
  email subscription confirmation is a manual step (click the link in AWS's confirmation
  email); Terraform cannot confirm it, there is no paging integration, and unconfirmed
  subscriptions do not deliver alerts. A production deployment must verify a confirmed
  recipient or attach another subscriber.

## Observability, business metrics, and stuck-order detection (Phase 8.3)

- **Not live-AWS verified.** The per-environment CloudWatch dashboard, 14 alarms, the
  API Gateway 429 metric filter, EMF business-metric extraction, and the stuck-order script
  have been validated with static Terraform assertions and local/moto/unit tests only. No
  dashboard has been rendered against real CloudWatch, no EMF event has been extracted in a
  live account, no access-log metric filter has been exercised against real API Gateway logs,
  no alarm has evaluated live metrics or delivered an SNS notification, and
  `scripts/check_stuck_orders.py` has not scanned a real deployed DynamoDB/SQS account.
- **Business metrics are best-effort EMF counts.** `OrdersSubmitted`, `DuplicateOrderReplays`,
  `IdempotencyConflicts`, `OrdersConfirmed`, and `OrderRejections` (with bounded `Outcome`
  `out_of_stock`/`price_changed`) are emitted by handler code on specific successful/expected
  outcome paths. EMF extraction is at-least-once and is not billing-grade or exactly-once;
  counts can duplicate or be delayed, and handlers that fail before emission produce no
  outcome metric. `OrdersConfirmed` includes newly confirmed flash orders and newly created
  legacy-path orders; duplicate/already-finalized no-ops do not add a count. Expected
  rejections are intentionally separate from Lambda `Errors`, so an `OrderRejections` spike
  is a business signal, not proof of infrastructure failure. `PendingOutboxEvents` is not
  emitted by a Lambda and only exists after `scripts/check_stuck_orders.py
  --publish-metrics` runs.
- **Bounded dimensions mean less diagnostic detail by design.** Business metrics use only
  `Environment` and optional `Outcome`; no order ID, customer ID/subject, sale ID,
  correlation ID, email, phone, address, or payload appears as a dimension or EMF property.
  Investigate individual orders through structured CloudWatch Logs by
  `correlation_id`/`order_id` instead. The handlers only receive
  `ENVIRONMENT`/`METRICS_NAMESPACE` environment variables; local/direct invocations default
  to `dev` and `FlashRush/Business`.
- **429/throttling visibility has limits.** API Gateway HTTP APIs do not expose a separate
  native 429 count metric here, so `ApiGateway429Count` is derived from the JSON access log
  with pattern `{ $.status = "429" }` on the existing log group. It counts only requests
  that reach the access-log stage, has no data until a 429 is logged, depends on the access
  log retaining a `status` field, is a custom metric with a small cost, and is dashboard
  visibility only — no dedicated 429 alarm exists. The filter pattern was validated against a
  synthetic sample event matching the declared access-log format, not against live API
  Gateway log records.
- **SQS oldest-message age is not complete stuck-order detection.** It measures messages
  waiting in SQS only. It cannot detect a DynamoDB order left in `queued` status whose outbox
  event never reached SQS, or an outbox record left `PENDING`. The dashboard, alarm
  description, observability doc, and operations runbook all state this caveat explicitly.
- **Stuck-order script is point-in-time and externally scheduled.** `scripts/check_stuck_orders.py`
  scans the `orders` table for old `queued` orders, scans `outbox` for old `PENDING` records,
  and reads `orders_dlq` depth; it does not discover every possible stalled state, repair
  anything automatically, or run continuously by itself. It is read-only unless
  `--publish-metrics` is passed. No Terraform scheduler, IAM role, or stuck-order alarm is
  created; periodic monitoring requires an external schedule/runbook process with suitable
  credentials (see `docs/observability.md`). Without such a run, `PendingOutboxEvents`,
  `StuckQueuedOrders`, and `StuckPendingOutboxEvents` have no data. The script uses DynamoDB
  scans, whose cost/read load grows with table size and run frequency. Its console report
  includes bounded order/outbox ID samples for investigation (never payload/customer fields),
  while published metrics are count-only with the `Environment` dimension.
- **Dashboard scale/cost.** The environment dashboard references more than 50 metric series
  and is billed at the CloudWatch custom-dashboard rate in the no-Free-Tier cost model; it is
  one dashboard per environment, so each additional environment adds
  dashboard/alarm/custom-metric/log cost (see `docs/cost-analysis.md`). Native service metrics
  are eventually consistent, custom series are sparse until traffic or a script run, and no
  dashboard/alert paging integration is included (the ops email subscription remains
  optional and manually confirmed).
- **No real AWS deployment.** See the top of this file and `docs/deployment.md`; none of the
  Phase 8.3 monitoring has been exercised against a live account.

## CI, dependency, and warning maintenance (Phase 8.4)

- **CI has not yet run on GitHub-hosted runners.** No commit or push was performed, so the
  workflow in `.github/workflows/ci.yml` was verified with equivalent local commands and
  static invariant tests (`tests/unit/test_ci_configuration.py`), plus the workflow YAML
  parse; remote execution on GitHub Actions is still to be observed. No AWS credentials or
  secrets are referenced and no deployment step exists.
- **Packaging smoke bytecode filtering in dirty local trees.**
  `scripts/smoke_lambda_package.py` skips `__pycache__`/`.pyc`, matching a clean CI
  checkout where Terraform's `archive_file` also sees no bytecode (CI runs the smoke test
  before pytest). A dirty local `src/` containing bytecode would be included by Terraform's
  archive but skipped by the smoke script; the smoke script still verifies zip-root
  structure and handler imports from the extracted package.
- **Direct version pins, not a full hash-locked lockfile.** Runtime, test, and load-test
  dependencies in `requirements.txt` / `requirements-loadtest.txt` are exact-pinned, and CI
  tools are exact-pinned (`pip-audit==2.10.1`, `checkov==3.4.20`), but transitive Python
  dependencies are still resolved by pip at install time (no lockfile with hashes).
  Dependabot grouping reduces PR noise and only proposes updates; every dependency update
  still needs the full test suite and Python 3.12 compatibility checks.
- **Project dependency audit is clean; Checkov transitive tooling has unresolved advisories.**
  `pip-audit -r requirements.txt -r requirements-loadtest.txt --strict` reports no known
  vulnerabilities (2026-12-31). A full local-environment audit (`pip-audit --local`, which
  also includes installed Checkov scanner dependencies) reports 12 advisory results across
  3 transitive dependencies of `checkov==3.4.20`: `asteval==1.0.6` (`PYSEC-2026-3807` and
  `GHSA-9w56-46f6-3qhx`; fixed upstream in 1.0.9, but Checkov 3.4.20 pins `asteval==1.0.6`
  exactly and no newer Checkov release is available on PyPI), `ecdsa==0.19.2`
  (`PYSEC-2026-1325`, aliases `GHSA-wj6h-64fc-37mp` / `CVE-2024-23342`; no fixed release), and
  `orjson==3.13.0` (`PYSEC-2026-4403`, `PYSEC-2026-4404`, `PYSEC-2026-4405`,
  `PYSEC-2026-4406`; latest version, unfixed upstream). These packages are not in project requirements or the Lambda package;
  they are used only by local/CI IaC scanning tooling. No broad exclusions were added; CI
  installs Checkov only in the isolated Terraform job and keeps project `pip-audit` scoped
  to the project requirements. Revisit when Checkov releases compatible fixed dependencies.
- **Third-party warnings remain (no project-generated warnings).** The final Phase 8.6 full
  run reports `719 passed, 6477 warnings` (`223.56s`) (Phase 8.5 final run: `708 passed,
  6449 warnings` in `202.77s`; earlier Phase 8.5 run: `708 passed, 6471 warnings` in
  `132.86s`; Phase 8.4 final run: `703 passed, 6465 warnings`; Phase 8.4 earlier run:
  `703 passed, 6455 warnings`; Phase 8.2.1: `629 passed, 6242 warnings`; Phase 8.3: `695
  passed, 6440 warnings`). All are third-party `DeprecationWarning`s at
  `.venv/Lib/site-packages/botocore/auth.py:424` (`datetime.datetime.utcnow()` in
  botocore 1.35.99; 6475 occurrences in the final Phase 8.6 run, 6447 in the final Phase 8.5
  run / 6469 in the earlier Phase 8.5 run / 6453 in the earlier Phase 8.4 run) and
  `.venv/Lib/site-packages/locust/user/users.py:35` / `locust/contrib/fasthttp.py:30`
  (`geventhttpclient.useragent.ConnectionError` deprecation in Locust 2.48.0; one occurrence
  each). No `PendingDeprecationWarning`, `RuntimeWarning`, or project-generated warnings
  were observed. Counts vary slightly between runs with integration-test AWS client calls.
  No global warning filters were added; these are dependency-maintenance items for future
  compatible botocore/Locust/geventhttpclient updates.

## No IAM policy simulation

Least-privilege is achieved by construction (each role's policy document only lists the
actions/resources that handler's code calls — verifiable by reading `iam.tf` next to the
handler file it's paired with) and pinned by static assertions in
`tests/unit/test_terraform_security.py` and
`tests/unit/test_terraform_notifications.py` (including the inventory read/admin split,
X-Ray permissions for every actively traced Lambda, and the notify role's SNS/DLQ
scoping), but not verified by `aws iam simulate-principal-policy` against a live account.

## Checkov skips are judgment calls, not free passes

49 Checkov findings are skipped with inline justification (45 in the application
configuration: VPC placement, customer-managed KMS keys, Lambda-level dead-letter config,
code signing, and other documented trade-offs; 4 in the state bootstrap configuration:
S3 access logging, cross-region replication, customer-managed KMS CMK, and event
notifications — see `docs/security.md`). These are
defensible trade-offs for this project's scope and threat model, not universally "safe to
ignore" — a different deployment context (e.g., actually handling payment card data) would
need to revisit several of them, especially the deliberate WAF trade-off (AWS WAF cannot be
attached directly to an API Gateway HTTP API; native HTTP API route throttling is configured
instead, and managed-rule/rate-based WAF protection would require CloudFront+WAF or a REST
API — see `docs/security.md`) and the localhost placeholder for the Cognito OAuth callback
URL.

## Order total validation is simplistic

`validate_order` checks `sum(quantity * unit_price) == total` within a $0.01 tolerance. It
does not model tax, shipping, discounts, or currency — a real order system would need all of
those, and this schema would need to change to support them.

## moto vs. real AWS (ADR-003)

The SQS redrive-to-DLQ behavior, DynamoDB conditional writes, and SNS→SQS delivery are all
verified against moto's simulation of those APIs, not real AWS. `notify`'s partial batch
failure response and retry checkpoint behavior are verified at the handler/local-harness
level; moto does not simulate managed Lambda event-source-mapping retry/on-failure
destinations, SNS fan-out delivery, or AWS email subscription confirmation. moto is
generally accurate for these specific behaviors (that's why ADR-003 chose it), but
"generally accurate" is not "AWS itself" — see ADR-003 for the explicit trade-off.
