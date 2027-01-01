# Security

This document describes the security controls implemented in the repository,
the remaining limitations, and the choices deliberately deferred. The
architecture has **never been deployed to AWS** (`terraform apply` has never
been run); all verification is static Terraform validation/scanning and
moto-mocked application tests. See `docs/limitations.md` and
`docs/decisions/005-api-authentication-and-authorization.md` (ADR-005) and
`docs/decisions/006-notification-reliability-and-alert-separation.md` (ADR-006).

## Implemented controls

### Authentication and API authorization (Phase 8.1)

- **Cognito customer user pool** (`infrastructure/terraform/auth.tf`):
  email usernames, admin-only account creation (`allow_admin_create_user_only =
  true`), MFA required with software-token MFA, strong password policy
  (minimum 12 characters with upper/lower/number/symbol), 7-day temporary
  passwords, `deletion_protection = "ACTIVE"`, and `lifecycle { prevent_destroy = true }`.
- **Public app client without a secret** (`generate_secret = false`), OAuth
  authorization-code flow, SRP and refresh-token auth flows, token revocation
  enabled, 1-hour access/id tokens, 7-day rotating refresh tokens with a
  revocation-enabled client and 30-second rotation grace period. The callback
  URL is configurable (`cognito_callback_url`, default
  `http://localhost:3000/callback` development placeholder; use an HTTPS
  callback before non-local deployment).
- **Resource server scopes** (`orders:write`, `orders:read`,
  `inventory:read`) under the configurable identifier
  `flashrush-api` (`cognito_resource_server_identifier`). Access tokens carry
  scopes as `flashrush-api/<scope>`.
- **HTTP API JWT authorizer** (`aws_apigatewayv2_authorizer.cognito_jwt`) with
  issuer bound to the user pool and audience bound to the public app client ID.
  API Gateway validates signature, issuer, audience, expiry, and required route
  scopes before invoking any Lambda.
- **Every live route requires JWT + scope**:

  | Route | Required scope | Handler |
  |---|---|---|
  | `POST /sales/{sale_id}/orders` | `flashrush-api/orders:write` | `handlers.place_order` |
  | `GET /orders/{order_id}` | `flashrush-api/orders:read` | `handlers.order_status` |
  | `GET /sales/{sale_id}/inventory` | `flashrush-api/inventory:read` | `handlers.inventory` |

- **Legacy public route removed.** The unauthenticated `POST /orders` route,
  its API Gateway integration, and its API Gateway invoke permission are
  removed from Terraform. The legacy `handlers.validate_order` handler and the
  SQS→`process_order` legacy pipeline remain internally for regression coverage
  (`tests/integration/test_pipeline.py`) but are not reachable from the API
  Gateway HTTP API.
- **Verified identity only.** Handlers derive the caller identity solely from
  `requestContext.authorizer.jwt.claims.sub`, which API Gateway populates after
  validating the JWT. `src/common/auth.py` validates that `sub` is a non-empty,
  unpadded string of at most 256 UTF-8 bytes with no ASCII control characters.
  Missing/malformed authorizer data returns `401 {"error":"unauthorized"}`.
  Request bodies, arbitrary headers (including a raw `Authorization` header in
  direct invocations), and unverified JWT payloads are never trusted as
  identity. Flash order bodies that contain `customer_id` are rejected with HTTP
  400; the verified subject is used instead.
- **Browser/mobile token handling remains client-side.** This repository only
  provisions the Cognito user pool, app client, resource server, and authorizer;
  it does not ship a login UI or token-storage implementation.

### Customer-scoped ownership and idempotency

- New flash orders store the verified subject in both `customer_id` and
  `owner_subject`. The outbox payload retains `customer_id` (the verified
  subject) for downstream processor compatibility.
- `GET /orders/{order_id}` is owner-only: the verified subject must exactly
  match the stored `owner_subject`. Unknown orders, orders owned by another
  subject, and legacy orders lacking `owner_subject` all return the identical
  `404 {"error":"order_not_found"}` response, preventing an existence oracle.
  Responses use an explicit allowlist of customer-facing fields and set
  `Cache-Control: no-store`; internal fields (`customer_id`, `owner_subject`,
  `correlation_id`, `idempotency_key`, `request_hash`, items, totals, outbox
  contents) and AWS error details are never returned.
- Idempotency is scoped by `(sale_id, verified subject, Idempotency-Key)`.
  The idempotency table range key is a deterministic collision-safe
  `v1:<sha256>` digest of the canonical `(sale_id, owner_subject,
  client_idempotency_key)` tuple; records store `owner_subject` and
  `client_idempotency_key`, and handlers also check the stored owner on replay.
  The canonical `request_hash` includes the verified subject. Two customers
  using the same `Idempotency-Key` on the same sale get independent records;
  reusing a key with a different payload returns `409
  {"error":"idempotency_conflict"}`. The 24-hour `expires_at` TTL is
  intentionally preserved from ADR-004.

### Inventory read/admin separation

- `GET /sales/{sale_id}/inventory` is served by the read-only
  `handlers.inventory` Lambda. Its execution role grants only
  `dynamodb:Query` and `dynamodb:GetItem` on the inventory table (plus its own
  CloudWatch Logs and X-Ray). Its handler rejects non-HTTP events with
  `403 {"error":"http_get_only"}` and non-`GET` HTTP methods with `405`.
- Inventory creation lives in the separate `handlers.inventory_admin` Lambda
  with its own role granting only `dynamodb:PutItem` on the inventory table
  (plus its own logs and X-Ray). It has no API Gateway route, no Lambda invoke
  permission for API Gateway, bounded concurrency (5), and accepts only a
  direct administrative payload with exactly `operation`, `sale_id`, and
  `items`. API-Gateway-shaped events are rejected with `403
  {"error":"direct_invocation_only"}`. Existing inventory cannot be reset
  (atomic conditional transaction; conflicts return `409`).

### Throttling and WAF limitation

- The HTTP API `$default` stage configures configurable native route throttling:
  `api_throttle_rate_limit` (default 50 requests/second) and
  `api_throttle_burst_limit` (default 100 requests), both validated to be
  positive.
- **AWS WAF cannot be attached directly to an API Gateway HTTP API.** This
  configuration therefore has no WAF association. A production deployment that
  needs managed rule groups or rate-based WAF rules must place CloudFront (with
  WAF) in front of the HTTP API or use a REST API with a WAF association. This
  is a documented architecture limitation, not an oversight.

### Logging and data handling

- Structured logs include correlation/order identifiers and generic event
  messages. Handlers never log JWTs, `Authorization` headers, raw authorizer
  claims, customer subjects, or other customer-sensitive identity. Validation
  and authentication errors log only safe event descriptions and correlation
  IDs; responses do not echo identity or internal AWS error details.
- A missing or malformed verified-subject claim is handled as a generic `401`.
- Client-supplied `x-correlation-id` values are bounded to
  `[A-Za-z0-9._:-]{1,128}` (whitespace trimmed); invalid values are ignored and
  replaced with a fresh UUID, preventing control-character/log bloat injection.
- `.env.example` documents shape only; no secrets are stored in the repository.
  Terraform reads no credential files from the repository.

### Notification and operational-alert separation (Phase 8.2)

- **Separate SNS topics.** Customer order notifications remain on
  `aws_sns_topic.order_notifications`. All CloudWatch alarms publish
  exclusively to the dedicated encrypted
  `aws_sns_topic.order_operations_alerts`
  (`${project_name}-${environment}-order-operations-alerts`, KMS
  `alias/aws/sns`). No alarm action references the customer topic, and the
  `notify` role has no permission to publish to the operations topic.
- **No customer PII in operational alarm messages.** Alarm names,
  descriptions, dimensions, and SNS alarm payloads contain only CloudWatch
  resource/metric metadata and remediation guidance — no customer names,
  email addresses, phone numbers, addresses, or customer identifiers.
  Operators investigate notification failures in CloudWatch Logs using
  `correlation_id`/`order_id` as documented in `docs/observability.md`.
- **Optional, manually confirmed ops email.** `alarm_notification_email`
  defaults to `""`; empty/whitespace values create no email subscription, so
  alarms publish only to the SNS topic with no email delivery. If configured,
  AWS email subscriptions require manual confirmation via AWS's confirmation
  email before alerts are delivered. No alert-delivery guarantee is claimed
  when the address is unset or unconfirmed.
- **Notification failure handling and DLQ.** `notify` returns DynamoDB
  Streams partial-batch failures using each failed record's
  `dynamodb.SequenceNumber` as `itemIdentifier`, stops at the first failure,
  preserves earlier successful publishes, fails loudly when no sequence
  number is available, and ignores irrelevant events without failure. Failed
  or exhausted records are sent by the event source mapping's `on_failure`
  destination to the standard, SSE-SQS-encrypted `notification_dlq` (14-day
  retention). The `notify` execution role is granted only `sqs:SendMessage`
  on that queue — no receive/delete/attributes access and no permission on
  other queues. Delivery remains at-least-once, never exactly-once:
  duplicates are possible and downstream consumers must deduplicate by
  `order_id`.

### Observability, business metrics, and stuck-order tooling (Phase 8.3)

- **Per-environment CloudWatch dashboard and expanded alarms.** Terraform creates one
  dashboard per environment (`${project_name}-${environment}-flashrush`) referencing only
  resources defined in this configuration, adding no public resources, buckets, or log-query
  widgets. All 14 CloudWatch alarms (the 10 pre-existing plus four missing-coverage alarms:
  API Gateway 5xx, `process_order` throttles, `orders_queue` oldest-message age, and
  `orders` table throttles) still publish exclusively to the dedicated
  `order_operations_alerts` SNS topic, never the customer notification topic. Alarm
  descriptions remain metadata/remediation text with no customer PII; the four new
  thresholds are validated positive variables. `tests/unit/test_terraform_observability.py`
  pins alarm uniqueness/routing, dashboard metric references/dimensions, and absence of
  accidental public resources.
- **Business metrics use bounded, non-identifying EMF dimensions only.** `place_order` and
  `process_order` emit CloudWatch EMF events to stdout (`src/common/metrics.py`); the Lambda
  log-writing permission already covers ingestion, so no `cloudwatch:PutMetricData` IAM
  permission was added to these roles. Metrics carry only `Environment` and the optional
  bounded `Outcome` (`out_of_stock`/`price_changed`) as dimensions. Metric names and units
  are validated against bounded identifier patterns, outcomes are restricted to the fixed
  `ALLOWED_OUTCOMES` set, and non-finite values or invalid names are rejected. Order IDs, sale IDs, customer subjects/IDs,
  correlation IDs, email addresses, phone numbers, addresses, and payloads are never metric
  dimensions or EMF properties. Expected business rejections are separate from Lambda
  errors/infrastructure alarms. Only `place_order` and `process_order` receive the
  `ENVIRONMENT`/`METRICS_NAMESPACE` environment variables.
- **API Gateway 429 metric filter has no customer dimensions.** The single
  `aws_cloudwatch_log_metric_filter.api_gateway_429` runs on the existing API Gateway log
  group with pattern `{ $.status = "429" }` and publishes
  `FlashRush/Operational/ApiGateway429Count` with only the `Environment` dimension. It
  matches the declared access-log JSON `status` field, which is a response-status string,
  not request/customer data. The access-log format and metric-filter dimensions are checked
  for customer/order identifiers by static tests. This is dashboard visibility only, not an
  alarm, and has the limitations documented in `docs/observability.md`.
- **Stuck-order script minimizes data exposure.** `scripts/check_stuck_orders.py` is
  read-only by default and scans only projected `status`/timestamp/identifier fields
  (`order_id`, `created_at` for `orders`; `outbox_id`, `order_id`, `created_at` for
  `outbox`); it never reads or prints outbox payloads or customer fields. Its console JSON
  report includes bounded ID/age samples for operational investigation, while
  `--publish-metrics` publishes only counts with the `Environment` dimension:
  `PendingOutboxEvents` (`FlashRush/Business`) and `StuckQueuedOrders` /
  `StuckPendingOutboxEvents` (`FlashRush/Operational`). Error output reports only the
  exception type, not exception messages/identifiers. No Terraform scheduler or IAM role is
  created for the script; an operator or external scheduled job must supply its own
  least-privilege credentials (`dynamodb:Scan` on the two tables, `sqs:GetQueueAttributes`
  on `orders_dlq`, and `cloudwatch:PutMetricData` only when publishing metrics).
- **Operational limits remain explicit.** The 429 filter and EMF metrics are log-derived
  custom metrics (at-least-once extraction; no data until matching events occur), and SQS
  oldest-message age is not a complete stuck-order detector. The script is point-in-time,
  scan-based, and not live-AWS verified. See `docs/observability.md`,
  `docs/operations-runbook.md`, and `docs/limitations.md`.

### Terraform state and deployment safeguards (Phase 8.6)

- **Current state architecture is local-only; no remote bucket exists.** Before
  Phase 8.6 the application Terraform had no backend block and would use local
  state. Phase 8.6 adds a **partial S3 remote state** backend (`backend "s3"` with
  `encrypt = true` and `use_lockfile = true`) and requires Terraform `>= 1.11.0`
  for generally available S3-native state locking, matching AWS Prescriptive
  Guidance (local/CI Terraform 1.17.3). No `backend.hcl`, remote
  bucket, or remote state was created; no `terraform init -migrate-state` was run.
  Offline validation uses `terraform init -backend=false -input=false` only.
- **Separate bootstrap state bucket configuration.** `infrastructure/bootstrap/`
  (never applied; offline-validated only) defines a dedicated S3 bucket protected
  with `force_destroy = false`, `lifecycle { prevent_destroy = true }`, bucket
  ownership `BucketOwnerEnforced`, all four public-access-block settings `true`,
  versioning `Enabled`, default SSE-S3 (`AES256`) encryption, a lifecycle rule
  aborting incomplete multipart uploads after 7 days and expiring noncurrent
  versions after 365 days, and a bucket policy denying all `s3:*` when
  `aws:SecureTransport` is `false` (HTTPS/TLS only). The bucket is separate from
  application infrastructure/state and its name is supplied as an untracked
  variable, never committed. Four Checkov S3 findings (access logging,
  cross-region replication, customer-managed KMS CMK, event notifications) are
  skipped inline with documented reasons; see `docs/limitations.md`.
- **Least-privilege per-environment state access.** The bootstrap configuration
  creates separate IAM policies for `dev`, `staging`, and `production` via the
  validated `environments` variable; the policies are created but not attached to
  any principal by this configuration. Each policy separates the two object
  scopes and restricts bucket listing:
  - **State object permissions:** `s3:GetObject` and `s3:PutObject` on the exact
    state object `${prefix}/${environment}/terraform.tfstate` only. There is
    deliberately **no `s3:DeleteObject` on the state object**, because Terraform
    does not delete state; even with bucket versioning, removing this permission
    prevents the deployment principal from deleting the current state object.
  - **Lock object permissions:** `s3:GetObject`, `s3:PutObject`, and
    `s3:DeleteObject` on the exact S3-native lock object
    `${prefix}/${environment}/terraform.tfstate.tflock` only. `DeleteObject` is
    required on `<state-key>.tflock` to release the lock; restricting it to the
    lock object keeps state deletion impossible.
  - **Bucket listing:** `s3:ListBucket` on the state bucket only, restricted by an
    `s3:prefix` `StringEquals` condition to that environment's exact state and
    lock object paths. No other bucket-level permissions (such as
    `s3:GetBucketLocation` or `s3:GetBucketVersioning`) are granted, and no
    wildcard actions, no DynamoDB lock table, and no cross-environment or
    cross-bucket access is allowed.

  A future operator must attach only the target environment's policy from
  `terraform_state_access_policy_arns` to its approved deployment principal outside
  this configuration. Per-environment keys are `flashrush/dev/terraform.tfstate`,
  `flashrush/staging/terraform.tfstate`, and `flashrush/production/terraform.tfstate`.
  The backend key is supplied at `terraform init` before Terraform evaluates
  variables, so no in-configuration guard can compare it with `var.environment`;
  per-environment `backend.<env>.hcl.example` templates and the two-person pre-init
  check in `docs/deployment.md` keep them aligned.
- **Account, region, and environment safeguards.** Both AWS providers set
  `allowed_account_ids = [var.expected_aws_account_id]` with a **required**
  12-digit account ID variable (no invented/committed account ID and no embedded
  credentials). A mismatched AWS account fails provider validation at plan/apply
  time, not silently. `environment` is validated to `dev`/`staging`/`production`;
  `aws_region` defaults to `us-east-1` (preserved) and is validated; `ap-south-1`
  is only a proposed cost-model assumption pending confirmation, not a Terraform
  default. No "type yes to deploy" acknowledgement variable was added because a
  static flag gives false confidence; account guard, explicit inputs, plan review,
  and human approval are the real controls. `default_tags` adds `Environment` to
  taggable application resources for cost allocation, though AWS tag activation is
  a manual account step.
- **Persistent-resource deletion protection.** All four DynamoDB tables
  (`orders`, `inventory`, `idempotency`, `outbox`) now enable
  `deletion_protection_enabled = true` plus `lifecycle { prevent_destroy = true }`;
  PITR remains enabled on all four. The Cognito user pool retains
  `deletion_protection = "ACTIVE"` and now also has `prevent_destroy = true`. The
  bootstrap state bucket has `prevent_destroy`/`force_destroy = false`. SQS
  retention is preserved (4-day `orders_queue`, 14-day DLQs) and disposable
  queues/Lambda/API Gateway/IAM/CloudWatch resources are deliberately not
  protected. Intentional replacement requires a reviewed PR, verified backups/PITR,
  explicit approval, and a separate reviewed change removing protections first.
- **State-file hygiene and CI isolation.** `.gitignore` covers `*.tfstate`,
  `*.tfstate.*`, `.terraform/`/`**/.terraform/`, local backend configs
  (`*.tfbackend`, `backend.hcl`, `backend.*.hcl`), Terraform plan files, crash logs,
  credential/private-key files, `.env*` (keeping `.env.example`), and local
  variable files while keeping `.terraform.lock.hcl` trackable. Static tests verify
  these patterns and that no state/credential files are tracked. CI validates both
  Terraform directories offline with read-only permissions, no AWS credentials, no
  Terraform plan/apply/destroy/migration, and no deployment workflow; Dependabot
  update PRs cannot deploy, and fork PRs have no deployment credentials to access.
- **Billing controls are not implemented.** No AWS Budgets resource, CloudWatch
  billing alarm, or Cost Anomaly Detection exists in this repository; deployment
  documentation requires a manually configured billing budget and spending alerts
  before creating paid resources. Cost estimates are not guarantees; see
  `docs/cost-analysis.md` and `docs/limitations.md`.

### Least-privilege IAM and encryption

- **One dedicated IAM role per Lambda**, each scoped to only the actions and
  resource ARNs that function uses (`infrastructure/terraform/iam.tf`):
  - `validate_order`: `sqs:SendMessage` to `orders_queue` only (legacy internal
    path, no API route).
  - `process_order`: SQS receive/delete/attributes on `orders_queue`, read/write
    on `orders`, read/update on `inventory`.
  - `notify`: read the `orders` stream, `sns:Publish` only to the customer
    `order_notifications` topic, and `sqs:SendMessage` only to
    `notification_dlq` (for the event source mapping's on-failure
    destination).
  - `inventory`: read-only (`Query`, `GetItem`) on `inventory`.
  - `inventory_admin`: `PutItem` only on `inventory`; no API route or API
    Gateway invoke permission.
  - `place_order`: `GetItem`/`PutItem` on `orders` and `idempotency`,
    `GetItem`/`ConditionCheckItem` on `inventory`, `PutItem` on `outbox`; no
    SQS permission.
  - `outbox_publisher`: `GetItem`/`UpdateItem` on `outbox`, read its stream,
    `sqs:SendMessage` to `orders_queue` and `outbox_publisher_dlq`.
  - `order_status`: `GetItem` only on `orders`.
  Each role also has scoped CloudWatch Logs permissions and X-Ray tracing
  permissions (`xray:PutTraceSegments`/`xray:PutTelemetryRecords`, pinned by
  `tests/unit/test_terraform_security.py` for all eight actively traced
  functions).
- **Encryption at rest**: SQS (`sqs_managed_sse_enabled`, including
  `notification_dlq`), DynamoDB (`server_side_encryption.enabled`), both SNS
  topics (`alias/aws/sns`), and CloudWatch Logs (AWS-owned default) all use
  AWS-managed encryption. Customer-managed KMS keys are a deliberate deferral
  below.
- **PITR and deletion protection enabled** on all four DynamoDB tables (PITR was pre-existing; `deletion_protection_enabled` and `prevent_destroy` added in Phase 8.6).
- **Schema validation** rejects malformed input before AWS writes; flash
  payloads reject client-supplied identity, prices, totals, order IDs, and
  unsupported fields.

### CI and supply chain

- **Hardened workflow.** `.github/workflows/ci.yml` runs on pushes and pull
  requests to `main` with workflow-level `permissions: contents: read` (no
  write scopes) and references no repository or AWS secrets.
  `actions/checkout`, `actions/setup-python`, and
  `hashicorp/setup-terraform` are pinned to verified full commit SHAs with
  version comments (`v7.0.1`, `v7.1.0`, `v4.0.1`); checkout disables persisted
  credentials (`persist-credentials: false`), and pip downloads are cached.
  `tests/unit/test_ci_configuration.py` pins these workflow invariants.
- **Python 3.12 and complete test exercise.** CI uses Python 3.12 (matching the
  `python3.12` Lambda runtime and Ruff `py312` target) and installs
  `requirements-loadtest.txt` (runtime + test + Locust). `FLASHRUSH_REQUIRE_LOCUST=1`
  makes a missing Locust installation fail instead of skipping Locust tests. CI
  runs Ruff over `src tests scripts loadtests`, Locust profile validation
  (`python -m locust -f loadtests/locustfile.py --list`), the offline Lambda
  packaging/import smoke test (`scripts/smoke_lambda_package.py`), and the full
  pytest suite.
- **Blocking dependency audit.** Direct requirements are pinned to versions
  verified on Python 3.12. CI installs pinned `pip-audit==2.10.1` and runs
  `python -m pip_audit -r requirements.txt -r requirements-loadtest.txt --strict
  --progress-spinner off`; findings or collection errors fail the workflow, with
  no `|| true` and no vulnerability exclusions. Current result (2026-12-31): no
  known vulnerabilities in project runtime, test, or load-test requirements.
  Checkov 3.4.20's unresolved transitive tooling advisories are documented
  below and in `docs/limitations.md`; CI keeps Checkov isolated in the Terraform
  job and does not include it in the audited project requirements.
- **Offline Terraform validation.** The Terraform job runs only `terraform fmt
  -check -recursive`, `terraform init -backend=false -input=false`, `terraform
  validate`, and Checkov 3.4.20 (`pip install checkov==3.4.20`) against both
  `infrastructure/terraform/` and `infrastructure/bootstrap/`. It requires no
  AWS credentials and never runs `terraform plan`, `terraform apply`,
  `terraform destroy`, `terraform init -migrate-state`, or AWS deployment commands.
  No deployment workflow exists; Dependabot and fork PRs have no deployment
  credentials/secrets to abuse.
- **Update automation.** `.github/dependabot.yml` checks pip (`/`), GitHub
  Actions (`/`), and Terraform providers (`/infrastructure/terraform` and
  `/infrastructure/bootstrap`) weekly, grouping minor/patch updates for Python,
  Terraform, and GitHub Actions to limit PR noise; major updates remain separate
  for review.
  See `docs/testing.md` for local validation commands and the latest verification
  results and Checkov skip count.

## Deliberately not implemented, with reasoning

- **AWS WAF on the HTTP API** — not supported directly by API Gateway HTTP
  APIs; requires CloudFront+WAF or a REST API. Native route throttling is
  configured instead.
- **Customer-managed KMS keys** (DynamoDB, Lambda env vars, CloudWatch Logs) —
  AWS-owned/managed keys already encrypt at rest; a CMK adds key-policy and
  rotation management not justified for this project's threat model. Each
  applicable resource has an inline `# checkov:skip=...` justification.
- **Lambda in a VPC** — would require a NAT Gateway (~$32+/month fixed cost)
  for these functions to reach AWS APIs; none of them use VPC-only resources
  (no RDS, no private-subnet-only services).
- **Code signing** — requires a separate AWS Signer profile and signing
  pipeline; disproportionate supply-chain overhead for this portfolio-scale
  project.
- **Cognito self-signup / hosted UI / custom domain** — customer accounts are
  admin-provisioned for this API-only pool; a production deployment would need
  to choose a hosted UI or custom OAuth front end and an HTTPS callback URL.
- **Fine-grained per-user API throttling / usage plans** — HTTP API stages
  support route-level throttle defaults (configured); per-user quotas or API
  keys are not modelled.
- **IAM policy simulation** — least-privilege is verified by construction and
  code review, not by `aws iam simulate-principal-policy`.
- **Real AWS deployment verification** — no `terraform apply` or live token
  validation has been performed; Cognito configuration, JWT validation, IAM
  trust policies, and Lambda packaging are validated statically and against
  moto-mocked tests only.
- **Remote state backend not deployed** — the S3 state bucket defined in
  `infrastructure/bootstrap/` does not exist yet; local state remains the current
  effective mode. State bucket access logging, cross-region replication, and a
  customer-managed KMS CMK are intentionally deferred. S3-native locking and the
  TLS-only bucket policy are offline-validated only.
- **No billing safeguards implemented** — AWS Budgets, CloudWatch billing alarms,
  and Cost Anomaly Detection are not provisioned by Terraform; a billing budget
  and spending alerts are documented manual prerequisites before paid resources.
- **No deployment workflow** — no CI/CD apply/destroy pipeline exists. Future
  deployment workflows must use protected approvals, OIDC/short-lived
  least-privilege credentials, and no secrets exposed to fork PRs or Dependabot.
- **Account guard scope** — `allowed_account_ids` is enforced by the AWS provider
  at plan/apply using supplied credentials; `terraform validate` alone does not
  verify account identity, and a caller who supplies the wrong expected account ID
  (while intentionally targeting that wrong account) cannot be stopped by this
  configuration. No acknowledgement variable was added because it would not add
  real enforcement.

## Remaining security limitations

- **Never deployed / untested against real AWS.** Cognito token issuance,
  API Gateway JWT authorizer behavior, IAM enforcement, and Lambda packaging are
  not proven in a live account. See `docs/limitations.md`.
- **Default OAuth callback is localhost.** `cognito_callback_url` defaults to
  `http://localhost:3000/callback`; it must be set to a production HTTPS URL
  before any non-local use.
- **No WAF.** Only native HTTP API route throttling limits request rates; there
  is no managed-rule/IPS or WAF rate-based protection.
- **Admin inventory invocation trusts IAM.** `inventory_admin` relies on IAM
  and the absence of an API route/invoke permission to restrict callers; any
  principal with `lambda:InvokeFunction` permission in the account could call
  it. There is no application-level admin authentication or audit trail beyond
  CloudWatch Logs.
- **No token validation inside handlers.** Handlers rely on API Gateway's JWT
  authorizer; direct Lambda invocation with a forged
  `requestContext.authorizer.jwt.claims` structure would be accepted, which is
  why API Gateway invoke permissions and IAM are part of the trust boundary.
- **No per-user rate limits.** Route throttling is shared across all callers;
  a single authenticated customer can consume the route budget.
- **Legacy orders are inaccessible via status API.** Orders created before
  Phase 8.1 lack `owner_subject`; returning an identical `404` is intentional
  to avoid leaking existence, but legacy customers cannot query those orders.
- **Idempotency TTL remains 24 hours.** After DynamoDB removes an expired
  record, a client reusing the same key can create a new order; this matches
  the pre-existing business behavior and was not changed in this phase.
- **Local harness auth is synthetic and local-only.** `Authorization: Bearer
  local:<subject>` is emulated by `scripts/local_api_server.py` and is not
  accepted or understood by the deployed Terraform configuration. Local test
  tokens are granted all three route scopes; dispatch still checks each route's
  required scope against that set, so the route-to-scope mapping is exercised
  locally (effective production mapping is pinned by Terraform static tests)
  but per-token scope restriction is not emulated.
- **Operational alert email is not guaranteed.** `alarm_notification_email`
  defaults to empty, creating no email subscriber; even when set, AWS email
  subscriptions remain `PendingConfirmation` until a human clicks the
  confirmation link. No paging integration exists, and the project has never
  been deployed, so SNS/SQS delivery and subscription confirmation are
  statically validated only. Customer notifications are at-least-once with
  duplicate possibility and require downstream deduplication by `order_id`;
  notification failure replay is manual (no replay script) and the on-failure
  destination carries stream/invocation metadata rather than the order payload.
  See ADR-006.
- **Third-party scan-tool advisories.** A full local-environment `pip-audit --local`
  (2026-12-31) reports 12 advisory results across 3 transitive dependencies of
  Checkov 3.4.20: `asteval==1.0.6` (`PYSEC-2026-3807` and `GHSA-9w56-46f6-3qhx`;
  fixed upstream in 1.0.9, but Checkov 3.4.20 pins `asteval==1.0.6` and no newer
  Checkov release is available), `ecdsa==0.19.2` (`PYSEC-2026-1325`, aliases
  `GHSA-wj6h-64fc-37mp` / `CVE-2024-23342`; no fixed release), and
  `orjson==3.13.0` (`PYSEC-2026-4403`, `PYSEC-2026-4404`, `PYSEC-2026-4405`,
  `PYSEC-2026-4406`; latest release, unfixed upstream). These packages are not in
  project requirements or the Lambda package; they are local/CI IaC scanning-tool
  dependencies. No broad exclusions were added; project `pip-audit` is clean. See
  `docs/limitations.md`.
- **Third-party warnings remain.** The final Phase 8.6 full-suite run emits 6477
  third-party `DeprecationWarning`s (6475 at botocore `auth.py:424` `datetime.utcnow`;
  1 each at Locust `user/users.py:35` and `contrib/fasthttp.py:30`
  `geventhttpclient.useragent.ConnectionError`) with zero project-generated warnings.
  No global warning filters were added; these are dependency-maintenance items tracked
  in `docs/limitations.md`.
- **CI workflow not yet run remotely.** The workflow was validated with local
  equivalent commands and static tests only; no commit/push has been performed, so
  its first GitHub-hosted run remains to be observed.
- **Monitoring and stuck-order tooling are not live-verified and delegate access
  to AWS IAM.** CloudWatch dashboard access, alarm configuration, and script
  credentials are governed by the deploying account's IAM; this repository does
  not provision a dedicated role or scheduler for `scripts/check_stuck_orders.py`.
  The script's DynamoDB scans can be expensive at scale, its output includes
  order/outbox identifiers on the operator's console (never as metric dimensions
  or customer PII), and `--publish-metrics` relies on the caller's
  `cloudwatch:PutMetricData` permission. EMF metrics, the 429 metric filter, and
  CloudWatch alarms have been validated statically and with mock/unit tests, not
  against live AWS. SQS age alone is not complete stuck-order detection; see
  `docs/limitations.md`.

Every Checkov skip has an inline `# checkov:skip=CKV_ID: reason` comment on the
actual Terraform resource — see
`infrastructure/terraform/{lambda,dynamodb,api_gateway}.tf` and
`infrastructure/bootstrap/main.tf` (four state-bucket skips: access logging,
cross-region replication, customer-managed KMS CMK, and event notifications).
Final Phase 8.6 Checkov results: application `262 passed, 0 failed, 45 skipped`;
state bootstrap `43 passed, 0 failed, 4 skipped` (49 justified skips total).
