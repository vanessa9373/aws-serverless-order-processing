# Recruiter Summary

**What it is:** A serverless order-processing pipeline — API Gateway → Lambda validation →
SQS → Lambda processor (idempotent, DynamoDB) → DynamoDB Streams → Lambda → SNS notification.
Handles the failure modes a real order system has to: duplicate submissions, processing
failures, retries, and a dead-letter queue for anything that genuinely can't be processed.

**Status:** Deployment-ready architecture. Every Lambda handler is real, working code, tested
against moto-mocked AWS with 12 passing tests including a verified SQS-to-DLQ redrive. The
Terraform is `fmt`/`validate`/Checkov-clean (106 passed, 0 failed, 18 explicitly justified
skips). **Never deployed to AWS** — no `terraform apply` has been run.

**Why it's relevant to Solutions Architect / Cloud Engineer / DevOps roles:**
- Demonstrates the specific failure-mode thinking a real distributed system needs: idempotency
  under at-least-once delivery, partial-batch-failure isolation, retry/DLQ mechanics actually
  verified (not just assumed) against real SQS semantics via moto.
- Least-privilege IAM by construction — three roles, each scoped to exactly what its function
  touches, not a shared execution role.
- Honest Checkov triage: 18 findings consciously accepted with written justification (no VPC
  to avoid a NAT Gateway cost, AWS-managed vs. customer-managed KMS keys, the one real gap —
  no API auth — flagged explicitly, not hidden) rather than either blindly satisfying every
  rule or ignoring the scanner.

**30-second pitch:** "I built a serverless order-processing pipeline — API Gateway through
Lambda validation, SQS, an idempotent processor, DynamoDB, and a notification fan-out via
Streams and SNS. It's not deployed, but everything's tested against mocked AWS — including
actually verifying SQS's retry-then-dead-letter-queue behavior fires correctly, not just
assuming it would. The Terraform passes validate and a Checkov security scan with every
skipped finding explicitly justified in writing, including the one real gap I left open: the
API has no authentication yet, and I say so directly rather than gloss over it."
