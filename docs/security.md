# Security

## Implemented

- **Least-privilege IAM**: three separate roles, one per Lambda, each granted only the specific
  actions on the specific resource ARNs that function touches — not a shared execution role
  with the union of every permission (`infrastructure/terraform/iam.tf`). E.g., `notify` can
  publish to the SNS topic and read the DynamoDB stream; it cannot write to the orders table
  or touch SQS at all.
- **Encryption at rest**: SQS (`sqs_managed_sse_enabled`), DynamoDB
  (`server_side_encryption.enabled`), SNS (AWS-managed KMS key), CloudWatch Logs (default) —
  all AWS-managed keys, documented as a conscious choice below, not an oversight.
- **Schema validation** rejects malformed input before it reaches any AWS resource
  (`src/common/schema.py`) — every field checked, every error reported at once.
- **Idempotent writes** (ADR-001) prevent duplicate-order attacks via retried/replayed requests
  from creating duplicate business records.
- **No secrets in the repo.** `.env.example` documents shape only. Terraform reads no
  credentials from files in this repo — deployment uses whatever credentials the operator's
  AWS CLI/CI role already has.
- **Dependency + IaC scanning in CI**: `pip-audit` (Python deps), Checkov (Terraform) — see
  `docs/testing.md` for actual results (106 passed, 0 failed, 18 justified skips).

## Deliberately not implemented, with reasoning

- **API authentication** (`authorization_type = "NONE"` on the API Gateway route). This
  project demonstrates the order-processing pipeline itself; adding Cognito/JWT or IAM auth is
  a standard, well-documented API Gateway feature, not a novel problem worth building out here.
  **Do not deploy this publicly without adding one.**
- **Customer-managed KMS keys** (DynamoDB, Lambda env vars, CloudWatch Logs) — AWS-owned/
  managed keys already provide encryption at rest; a CMK adds key-policy and rotation
  management overhead that isn't justified by this project's threat model. Each instance has
  an inline `# checkov:skip=...` comment explaining this at the resource.
- **Lambda in a VPC** — would require a NAT Gateway (~$32+/month fixed cost) for these
  functions to reach AWS service APIs, which this project's cost-safety rules avoid without
  explicit approval. These functions don't talk to anything that requires VPC placement (no
  RDS, no private-subnet-only resources).
- **Code signing** — requires a separate AWS Signer profile and signing pipeline; disproportionate
  supply-chain control for a portfolio-scale project.

Every skip above has a `# checkov:skip=CKV_ID: reason` comment on the actual Terraform
resource, not just here — see `infrastructure/terraform/{lambda,dynamodb,api_gateway}.tf`.
