# Testing

## Running everything

```bash
pip install -r requirements.txt
pytest tests/ -v
ruff check src tests scripts

cd infrastructure/terraform
terraform init -backend=false
terraform fmt -check
terraform validate
checkov -d . --compact --quiet
```

## Actual recorded output (2026-08-17)

```
$ pytest tests/ -v
...
12 passed in 3.29s

$ ruff check src tests scripts
All checks passed!

$ terraform fmt -check   →  exit 0
$ terraform validate     →  Success! The configuration is valid.

$ checkov -d infrastructure/terraform --compact --quiet
Passed checks: 106, Failed checks: 0, Skipped checks: 18
```

All 18 skips have an inline `# checkov:skip=CKV_ID: reason` comment on the actual resource —
see `docs/security.md` for what each one is and why.

## What's covered

| File | Tests | What's verified |
|---|---|---|
| `tests/unit/test_schema.py` | 8 | Validation logic: required fields, negative values, total-mismatch, multi-error reporting, order_id handling |
| `tests/integration/test_pipeline.py` | 4 | Full pipeline against moto: valid order → notification, invalid order rejected + never enqueued, duplicate idempotency, processing failure → retry → real DLQ redrive |

12 tests total, each pipeline stage invoked exactly as AWS would invoke it (API Gateway proxy
event, SQS batch event, DynamoDB Streams event) — built from what the previous stage actually
produced, not hand-typed fixtures that could drift from reality.

## What's not covered

- **No real AWS deployment test** — moto mocks the API surface, not IAM permission
  enforcement, service quotas, or actual Lambda cold-start/packaging correctness. See
  `docs/deployment.md`.
- **No load test at realistic production concurrency** — `scripts/load_test.py` measures the
  `validate_order` business-logic path at up to 20 concurrent threads in-process; see
  `docs/limitations.md` for exactly what that does and doesn't prove.
- **No IAM policy simulation** (e.g., `aws iam simulate-principal-policy`) confirming each
  role's least-privilege policy grants exactly what it claims to and nothing more — verified
  by reading `infrastructure/terraform/iam.tf`, not by an automated check.
