# Deployment

## Status classification (Phase 8.6)

**Nothing in this repository has been deployed to AWS.** No `terraform plan`,
`terraform apply`, `terraform destroy`, or state migration has been run, and no AWS
credentials are stored or configured by this project.

The Phase 8.6 safeguards are deliberately described in three separate categories so
nothing here overstates what exists:

### Implemented and locally validated

- The application Terraform (`infrastructure/terraform/`) declares a **partial S3
  remote backend** (`backend "s3"` with `encrypt = true` and `use_lockfile = true`)
  and requires Terraform `>= 1.11.0` (aligning with AWS Prescriptive Guidance's
  recommendation for generally available S3-native state locking; local and CI
  Terraform is `1.17.3`).
- A separate bootstrap configuration (`infrastructure/bootstrap/`) defines the
  protected S3 state bucket and per-environment least-privilege state-access IAM
  policies (one each for `dev`, `staging`, and `production`).
- The AWS providers in both configurations require an explicit
  `expected_aws_account_id` and set `allowed_account_ids = [var.expected_aws_account_id]`.
- `environment` is validated as `dev`, `staging`, or `production`; `aws_region`
  defaults to `us-east-1` and is validated. No default was silently changed to
  `ap-south-1`.
- Persistent resources have deletion protection: all four DynamoDB tables have
  `deletion_protection_enabled = true` plus `lifecycle { prevent_destroy = true }`,
  the Cognito user pool has `deletion_protection = "ACTIVE"` plus `prevent_destroy`,
  and the bootstrap state bucket has `prevent_destroy` and `force_destroy = false`.
- `.gitignore` excludes local state, plan files, backend/variable files, crash logs,
  credentials, and local secret files while keeping `.terraform.lock.hcl` trackable.
- CI validates both Terraform configurations offline (`fmt`, `init -backend=false`,
  `validate`, Checkov) with read-only permissions and no AWS credentials or
  deployment commands.
- Static tests cover backend configuration, bucket controls, generated
  per-environment state-access policy documents (state object vs `.tflock` lock
  object, exact `s3:prefix` listing, no cross-environment access), ignore patterns,
  account/region safeguards, deletion protection, CI isolation, environment-specific
  state keys, and documentation consistency.

### Configured but not deployed

- The remote S3 state bucket **does not exist yet**. The bootstrap configuration has
  only been formatted, initialized with `-backend=false`, and validated offline.
- `backend.hcl.example` and the per-environment
  `backend.{dev,staging,production}.hcl.example` templates are safe placeholder
  examples; no real bucket name, state key, account ID, or credentials are committed.
- `expected_aws_account_id`, provider `allowed_account_ids`, `default_tags`, and the
  deletion-protection flags are configuration only. They take effect only when a
  future operator supplies real account credentials and runs an approved plan/apply.
- The state bucket security controls (versioning, SSE-S3, public-access block,
  BucketOwnerEnforced, HTTPS-only policy, lifecycle rules, per-environment IAM
  policies) are defined but have never been applied or tested against live S3.
- `Environment` is applied through provider `default_tags` to taggable application
  resources, but AWS cost-allocation tag activation is an account-level action that
  is not automated here.

### Proposed for future deployment

- Creating the state bucket with `infrastructure/bootstrap/` after explicit review
  and approval, then migrating any future local state to it.
- AWS Budgets, CloudWatch billing alarms, and Cost Anomaly Detection. **None of these
  exists in Terraform or the AWS account today.** A billing budget and spending
  alerts are mandatory manual prerequisites before creating paid resources.
- A future deployment workflow with protected environment approvals, short-lived
  OIDC credentials, and least-privilege execution roles. **No deployment workflow is
  created in this phase.**
- Optional state-bucket hardening: S3 server access logging, cross-region
  replication, or a customer-managed KMS key.

## Local testing (supported today)

Python 3.12 is required (matching the Lambda `python3.12` runtime).

```bash
pip install -r requirements.txt           # runtime + test dependencies
pip install -r requirements-loadtest.txt  # optional Locust profiles (includes requirements.txt)
pytest tests/ -v          # moto-mocked pipeline
python scripts/demo.py    # runnable legacy-pipeline demonstration of the original 7 scenarios
```

For the current FlashRush API/outbox/inventory path, see the local Moto harness and Locust
instructions in [`docs/load-testing.md`](load-testing.md). All local tests and the harness are
local-only and cost $0; they do not exercise AWS managed integrations.

```bash
# Optional local API harness in another terminal
python scripts/local_api_server.py --port 8000
python -m locust -f loadtests/locustfile.py --headless -H http://127.0.0.1:8000 --load-profile smoke
```

## CI validation (offline, no AWS account required)

`.github/workflows/ci.yml` runs on pushes and pull requests to `main` with
workflow-level `permissions: contents: read`, pinned action commit SHAs, pip
caching, and **no AWS credentials or secrets**:

- The Python 3.12 `test` job installs runtime, test, and load-test dependencies
  (`requirements-loadtest.txt`), enforces Locust test execution
  (`FLASHRUSH_REQUIRE_LOCUST=1`), runs Ruff on `src tests scripts loadtests`,
  validates Locust profiles (`python -m locust -f loadtests/locustfile.py
  --list`), runs the offline Lambda packaging/import smoke test
  (`scripts/smoke_lambda_package.py`), runs full pytest, and runs pinned
  `pip-audit==2.10.1` against `requirements.txt` and `requirements-loadtest.txt`
  with `--strict` (findings fail CI; there is no `|| true`).
- The `terraform` job runs only offline validation of both configurations:
  `terraform fmt -check -recursive`, `terraform init -backend=false -input=false`,
  `terraform validate`, and Checkov 3.4.20 (`pip install checkov==3.4.20`) against
  `infrastructure/terraform/` and `infrastructure/bootstrap/`. It never runs
  `terraform plan`, `terraform apply`, `terraform destroy`, state migration, or AWS
  deployment commands.
- `.github/dependabot.yml` checks pip, GitHub Actions, and Terraform providers
  in both `infrastructure/terraform/` and `infrastructure/bootstrap/` weekly with
  grouped minor/patch updates per ecosystem (majors separate) to keep update PRs
  low-noise. Dependabot cannot deploy: the only workflow is read-only CI and it
  references no secrets or AWS credentials.
- Fork pull requests cannot access deployment credentials because none exist in the
  repository or CI workflow; the workflow uses `pull_request` (not
  `pull_request_target`), has read-only permissions, and has no AWS/OIDC steps.

The complete CI workflow was exercised with equivalent local commands and
static tests; it has not yet been run on GitHub-hosted runners because no commit
or push was performed.

## Current Terraform state status (local state; remote bucket not created)

Before Phase 8.6, the application Terraform had no backend block and would have used
**local state** (`terraform.tfstate` in `infrastructure/terraform/`) by default.
No state file is tracked in Git and no remote state bucket exists in AWS. Phase 8.6
adds the **partial S3 backend configuration** shown above, but only offline
`-backend=false` initialization/validation has been run. No `backend.hcl` exists in
the repository (only safe `backend*.hcl.example` templates), no remote backend has
been initialized, and **no state migration occurred**. The bootstrap configuration
intentionally has no remote backend and its own local state must be protected if it
is ever applied.

The previous local-state risk — accidentally committing state or local backend
configuration containing environment details — is mitigated by `.gitignore` and
static tests (see [`docs/security.md`](security.md) and [`docs/testing.md`](testing.md)).

## AWS account and region safeguards

Both Terraform configurations use `allowed_account_ids = [var.expected_aws_account_id]`
on the AWS provider:

- `expected_aws_account_id` is a **required** variable validated as a 12-digit AWS
  account ID. No real account ID is committed anywhere in this repository. If
  credentials resolve to any other account, Terraform provider validation fails at
  plan/apply time instead of silently targeting the wrong account.
- Supply the expected account at execution time through an untracked environment
  variable or ignored local variable file, for example
  `TF_VAR_expected_aws_account_id=<12-digit-account-id>`. Never commit credentials or
  account-specific files.
- `environment` is validated as `dev`, `staging`, or `production` and is used in
  resource names and the `Environment` tag. The backend state key is supplied
  separately at `terraform init` time and cannot be inspected by Terraform
  expressions; the per-environment backend templates and the operator checklist
  below keep the key aligned with `environment`.
- `aws_region` defaults to **`us-east-1`** (preserved from before Phase 8.6). Set it
  explicitly for each deployment; do not rely on an implicit region. `ap-south-1`
  remains only a **proposed cost-model assumption pending confirmation** in
  [`docs/cost-analysis.md`](cost-analysis.md) and is not the Terraform default or a
  silent switch.
- `TF_VAR_environment` and `TF_VAR_aws_region` should be set explicitly alongside the
  account ID for any future plan/apply, and the resolved account, region, and
  environment must be recorded in the change approval.
- No credentials, access keys, session tokens, profiles, or role ARNs are embedded
  in Terraform variables or files.

**Deployment acknowledgement guard:** no "type yes to deploy" Terraform variable or
similar acknowledgement flag was added. Such a flag gives false confidence: it can
be defaulted, copied into scripts, or passed without proof of review, while still
allowing an accidental apply. The real controls are the required account ID plus
`allowed_account_ids` provider failure, validated environment, explicit region,
plan review, and human approval (plus protected CI/environment controls for any
future deployment workflow).

`allowed_account_ids` is evaluated during provider configuration against the
resolved AWS credentials when Terraform plans/applies; `terraform validate` alone
does not prove your credentials match an account. Operators must verify the account
identity before approval.

## Future S3 remote state backend (configured, not deployed)

### Design

- **Separate bootstrap configuration:** `infrastructure/bootstrap/` creates one
  dedicated S3 bucket for Terraform state and per-environment least-privilege IAM
  policies. The bucket is not managed by, or stored in, the application state.
- **Application partial backend:** `infrastructure/terraform/provider.tf` contains:

  ```hcl
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }
  ```

  Bucket, key, and region are supplied only at init time from an **untracked** local
  backend config file (`backend.hcl`, ignored by Git). `backend.hcl.example` and the
  per-environment templates contain placeholders only.
- **S3-native state locking:** Terraform `1.11.0+` provides generally available
  S3-native locking with `use_lockfile = true`; this repository requires
  `>= 1.11.0` to align with AWS Prescriptive Guidance (local/CI Terraform is
  `1.17.3`). The lock object is stored in the state bucket alongside the state
  object as `<state-key>.tflock` (for example
  `flashrush/dev/terraform.tfstate.tflock`). **No DynamoDB lock table is created or
  needed.**
- **Encryption:** backend `encrypt = true`; bucket default encryption is SSE-S3
  (`AES256`) using the AWS-owned key. No credentials or account IDs are embedded in
  source or backend config.
- **Environment-specific state keys:** every environment must use a distinct key
  under the bucket prefix, for example:
  - `flashrush/dev/terraform.tfstate`
  - `flashrush/staging/terraform.tfstate`
  - `flashrush/production/terraform.tfstate`

  Per-environment safe templates are committed for each key:
  - `infrastructure/terraform/backend.dev.hcl.example` — `flashrush/dev/terraform.tfstate`
  - `infrastructure/terraform/backend.staging.hcl.example` — `flashrush/staging/terraform.tfstate`
  - `infrastructure/terraform/backend.production.hcl.example` — `flashrush/production/terraform.tfstate`

  Copy the template matching the intended environment to an untracked
  `backend.hcl` (or another ignored `backend.<env>.hcl`), replace
  `REPLACE_WITH_STATE_BUCKET_NAME`, and verify the key matches
  `TF_VAR_environment` and the region matches the state bucket before running
  `terraform init`. Never reuse one state key across environments. The backend key
  is read during `terraform init`, before Terraform evaluates `var.environment`, so
  there is no in-Terraform guard comparing them; the per-environment templates and
  two-person pre-init check are the safeguard.

### State bucket security controls

`infrastructure/bootstrap/main.tf` defines:

- S3 bucket with `force_destroy = false` and
  `lifecycle { prevent_destroy = true }` (accidental deletion protection; intentional
  removal requires a reviewed change that removes the guard first).
- Bucket ownership controls with `BucketOwnerEnforced` (ACLs disabled).
- Public access block with all four settings `true`.
- Bucket policy denying all `s3:*` requests where `aws:SecureTransport` is `false`
  (HTTPS/TLS-only access).
- Versioning `Enabled`.
- Default server-side encryption `AES256`.
- Lifecycle rules: abort incomplete multipart uploads after 7 days and expire
  noncurrent state versions after 365 days (current state is never expired).
- Least-privilege per-environment IAM policies (one each for `dev`, `staging`,
  `production` via the validated `environments` variable). Each policy separates
  the state object from its `.tflock` lock object:
  - **State object** `${prefix}/${environment}/terraform.tfstate`:
    `s3:GetObject` and `s3:PutObject` only. There is no `s3:DeleteObject` on the
    state object because Terraform does not delete state.
  - **Lock object** `${prefix}/${environment}/terraform.tfstate.tflock`:
    `s3:GetObject`, `s3:PutObject`, and `s3:DeleteObject`. Delete is required only
    to release the S3-native lock.
  - **Bucket listing:** `s3:ListBucket` on the state bucket only (the only
    bucket-level permission required by the Terraform S3 backend), restricted by
    an `s3:prefix` `StringEquals` condition to that environment's exact state and
    lock paths. No other bucket-level permissions (such as
    `s3:GetBucketLocation` or `s3:GetBucketVersioning`) are granted.

  No wildcard actions, no other buckets, no cross-environment access, and no
  permissions on the rest of the environment prefix are granted. The policies are
  created but **not attached** to any principal by this configuration; attach only
  the target environment's policy to its approved deployment principal.
- Deliberately skipped Checkov controls with documented reasons: S3 server access
  logging, cross-region replication, customer-managed KMS CMK, and S3 event
  notifications. These are not required for this portfolio scope; see
  [`docs/security.md`](security.md).

### Backend bootstrap procedure (future; not executed in Phase 8.6)

Do not run these steps as part of offline validation. Before any future paid
resources are created, complete the billing prerequisites below and obtain explicit
approval.

1. Confirm a **billing budget and spending alerts** exist in the target account (see
   "Billing requirements and cost risks").
2. Review `infrastructure/bootstrap/` and supply explicit, untracked values:
   `TF_VAR_expected_aws_account_id`, `TF_VAR_aws_region`, a globally unique
   `TF_VAR_state_bucket_name` (no account IDs, secrets, or real names committed),
   and the key prefix (default `flashrush`).
3. From `infrastructure/bootstrap/`, run offline validation first, then review a
   plan and apply only after explicit approval (bootstrap intentionally uses local
   state). Store its `terraform.tfstate` and backups encrypted outside the repository
   and never commit them; `.gitignore` excludes them.
4. Record `state_bucket_name`, `state_bucket_arn`, `state_object_prefix`,
   `state_keys`, and `terraform_state_access_policy_arns` from the outputs. Attach
   only the target environment's policy from `terraform_state_access_policy_arns`
   (`${project_name}-${environment}-terraform-state-access`) to its approved
   deployment principal outside this bootstrap configuration after review.
5. Create the untracked `infrastructure/terraform/backend.hcl` from the matching
   per-environment template (`backend.dev.hcl.example`,
   `backend.staging.hcl.example`, or `backend.production.hcl.example`) with the real
   bucket name, the environment-specific key, and the region; ensure the file is
   ignored before running any init that uses it, and verify the key matches
   `TF_VAR_environment`.

### Safe future state migration procedure (not performed in Phase 8.6)

No migration has been executed and no `terraform init -migrate-state` was run. If a
future deployment has real local state that must move to the remote backend:

1. Stop any other Terraform runs; confirm the target account, region, environment,
   state bucket, and unique state key. Confirm the bucket controls are applied.
2. Back up the existing local `terraform.tfstate` and any backup/lock artifacts to
   encrypted storage outside the repository; verify the backup can be read.
3. Ensure `backend.hcl` is untracked/ignored and that its `key` matches the selected
   `environment` (`flashrush/<environment>/terraform.tfstate`), bucket, and region.
   Because the backend key is read during `terraform init` before Terraform
   evaluates `var.environment`, no in-configuration guard can compare them; a second
   reviewer must explicitly verify the file and approve. `terraform init
   -backend-config=backend.hcl -migrate-state` copies state immediately rather than
   showing a plan preview, so run it only in an approved change window after verified
   backups. The first migration is an explicit, reviewed one-time operation, not
   part of normal CI or offline validation.
4. Verify the remote state object, versioning, and S3-native lock behavior before
   allowing any plan/apply; confirm no state or credentials are staged in Git. If
   verification fails, restore the local backup and stop.
5. Keep the bootstrap state and application state separate; do not migrate or delete
   the bootstrap state without a separate reviewed procedure.

All commands above are **future procedure documentation only** and were not executed
in Phase 8.6.

## Persistent resource protections and intentional replacement

Configured deletion protections (statically validated, not deployed):

- DynamoDB tables `orders`, `inventory`, `idempotency`, and `outbox`:
  `deletion_protection_enabled = true` and
  `lifecycle { prevent_destroy = true }`. PITR remains enabled on all four tables, and
  streams/encryption/TTL settings are preserved. Item-level TTL expiry in
  `idempotency` still works normally; deletion protection only guards table deletion.
- Cognito user pool `customers`: existing `deletion_protection = "ACTIVE"` plus
  `lifecycle { prevent_destroy = true }`.
- Terraform state bucket (bootstrap): `force_destroy = false` plus
  `lifecycle { prevent_destroy = true }`.
- Deliberately **not** protected with `prevent_destroy`: SQS queues, Lambda
  functions, API Gateway routes/stages, IAM roles/policies (including the bootstrap
  state-access IAM policies), SNS topics, log groups, and alarms. These are
  disposable/replaceable application infrastructure; protecting them would obstruct
  routine updates without protecting persistent data. SQS retention is preserved:
  `orders_queue` retains messages 4 days (`345600` seconds), each DLQ retains 14 days
  (`1209600` seconds), and redrive/visibility settings are unchanged.

**Intentional replacement review and approval:** never disable or delete protections
as a shortcut during a routine deploy. Any future replacement or destruction of a
protected table, the Cognito user pool, or the state bucket requires:

1. A written justification and blast-radius review in a pull request/change record,
   including data retention, backup/export/PITR restore verification, and customer
   impact.
2. A fresh encrypted backup/verified recovery point (for DynamoDB, confirm PITR and
   export a snapshot if needed; for the state bucket, back up current/noncurrent state
   versions; for Cognito, export/confirm user data needs).
3. Explicit human approval from the account owner/change approver, separate from the
   author, before editing protections.
4. A reviewed change that first removes the `prevent_destroy` lifecycle guard and, for
   DynamoDB/Cognito, disables the provider deletion protection flag, followed by an
   explicit plan reviewed by a second person. Destroy/replace only during the
   approved window; re-enable protections afterwards.

This phase did not modify any data or deploy any protection change.

## Billing requirements and cost risks

**Hard prerequisite before creating any paid AWS resource:** configure an **AWS
Budget** with actual and forecasted cost thresholds and **spending alerts**, plus a
CloudWatch billing alarm or Cost Anomaly Detection where available. **No AWS Budgets
resource, CloudWatch billing alarm, or Cost Anomaly Detection exists in Terraform or
this repository today.** Do not invent email addresses or account information:
configure alert recipients manually in the target account (or use approved existing
SNS/notification subscribers) before applying. The proposed configuration is
documented in [`docs/cost-analysis.md`](cost-analysis.md).

Proposed configuration (documentation only; **none of this is in Terraform today**):
create a monthly cost AWS Budget in USD with a limit approved from the estimate,
actual-cost notifications at 50%/80%/100% and a forecasted-cost notification at
100% to an approved SNS topic or manually confirmed recipient, plus a CloudWatch
billing alarm in `us-east-1` on the `AWS/Billing` `EstimatedCharges` metric (billing
alerts enabled in the account) and a Cost Anomaly Detection monitor. Keep recipient
addresses out of source control (supply them manually or via approved untracked
variables), activate `Project`, `ManagedBy`, and `Environment` as cost-allocation
tags, and repeat the budget review for every environment. A budget is an alerting
control, not a hard cap.

The cost model in `docs/cost-analysis.md` is an **estimate, not a guarantee or a
spending cap**. Unexpected charges can come from:

- **CloudWatch Logs** ingestion/storage (all nine log groups retain logs for 400 days;
  load tests, retries, verbose errors, and incident debugging increase volume).
- **Retries/redelivery** (SQS retries, DynamoDB Streams/Lambda retries, DLQ traffic,
  duplicate deliveries).
- **Polling** (Lambda's SQS event source long-polls even when the queue is mostly
  idle; each poll is an SQS request).
- **Data transfer** (internet egress, larger API payloads, added SNS subscribers).
- **Monitoring** (custom metric series beyond the modeled 10 streams at
  `$0.30/series/month` each, dashboards, alarms, X-Ray traces, Logs Insights scans,
  and optional script-published metrics).
- **State backend (future):** if the bootstrap state bucket is ever created, its S3
  storage/version history, request charges, and any optional logging/replication/KMS
  costs are extra and are **not included** in the scenario totals. The state bucket
  has not been created and bootstrap was not applied.

Additional cost controls currently in the repository: log retention 400 days, API
Gateway route throttling (default 50 req/s steady, 100 burst), Lambda reserved
concurrency limits, and local-only load tests (no deployed load tests have run; any
future deployed load test requires separate approval and budget review). Terraform
tags resources with `Project`, `ManagedBy`, and (via provider `default_tags`)
`Environment`; activating those cost-allocation tags in AWS Billing is a manual
account-level step and is not automated here.

## Deployment approval requirements (future)

No deployment workflow exists in this phase. Before any future CI/CD deployment:

- Require human review and explicit approval of a saved Terraform plan, with separate
  authorization for `apply`/`destroy`; no automatic apply on push or Dependabot PRs.
- Use a dedicated least-privilege deployment role scoped to the target account and
  state prefix, short-lived OIDC credentials, and GitHub environment protection
  rules/required reviewers; never store long-lived AWS keys in GitHub secrets.
- Keep pull requests from forks unable to access deployment credentials/secrets; do
  not use `pull_request_target` with untrusted checkout code and secrets.
- Make budget/spending alerts, account ID, region, environment, and state key
  explicit prerequisites recorded in the approval.
- Never run migration or destruction without the reviewed procedures above.

## Operational alerts after apply (future)

- All CloudWatch alarms publish only to the dedicated
  `order_operations_alerts_topic_arn` output topic
  (`order-operations-alerts`), never the customer notification topic.
- `alarm_notification_email` is optional and defaults to `""`. Leaving it empty (or
  whitespace) creates no email subscription — alarms publish to the SNS topic but no email
  is delivered. If you set it, **check the recipient mailbox and click AWS's subscription
  confirmation link** before relying on alerts; Terraform cannot confirm it and an
  unconfirmed subscription delivers nothing. Email is not a paging guarantee; attach and
  verify another subscriber if required.
- `notification_dlq_url` output points to the standard, SSE-SQS-encrypted DLQ that receives
  records whose notification processing exhausted retries/record age. Its alarm also
  publishes to the operational topic. There is no automated notification replay script;
  see the operations runbook.
- `cloudwatch_dashboard_name` output identifies the per-environment CloudWatch dashboard
  (`${project_name}-${environment}-flashrush`). After applying, run
  `python scripts/check_stuck_orders.py --project-name <project_name> --environment
  <environment> --region <region>` (optionally with `--publish-metrics`) to inspect old
  queued orders, old `PENDING` outbox records, and `orders_dlq` depth. No scheduler is
  created by Terraform; schedule it externally if periodic metrics/detection are needed
  (see `docs/observability.md` and `docs/operations-runbook.md`).

## What's verified vs. what deploying would additionally verify

Verified today, without any AWS account: `terraform fmt`, offline `terraform init
-backend=false -input=false`, and `terraform validate` for both
`infrastructure/terraform/` and `infrastructure/bootstrap/`; Checkov 3.4.20
(latest counts and justified skips recorded in [`docs/testing.md`](testing.md));
static tests for backend/state-bucket/account/deletion/CI/docs safeguards; the full
offline Lambda packaging/import smoke test (`scripts/smoke_lambda_package.py` builds
the `src/`-rooted zip shape and imports all 8 configured handlers); Ruff; the full
pytest suite including documentation consistency checks; Locust profile validation;
and a clean `pip-audit` of project requirements.

**Not verified**: that bootstrap or application `terraform apply` succeeds against a
real AWS account (IAM permissions, S3 bucket names/policies, account guard behavior,
service quotas, and region availability are untested); that the state bucket controls
or S3-native locking work live; that the CloudWatch dashboard renders, EMF business
metrics are extracted, the access-log 429 metric filter matches live logs, or
alarms/stuck-order scans work against deployed resources; that the deployed Lambda
zip (`data.archive_file.lambda_package`) works when invoked in Lambda; and that
managed DynamoDB Streams retry/on-failure delivery to `notification_dlq`, SNS
delivery, or the optional email subscription confirmation works in a live account.
See `docs/limitations.md`.
