# Changelog

## [0.1.0] - 2026-08-17

### Added
- Three Lambda handlers: `validate_order` (API Gateway), `process_order` (SQS, idempotent
  DynamoDB writes, partial-batch-failure reporting), `notify` (DynamoDB Streams → SNS)
- Order schema validation with multi-error reporting
- Structured JSON logging with correlation IDs threaded end-to-end
- 12 passing tests (moto-mocked AWS) including a real SQS redrive-to-DLQ verification
- Terraform IaC: API Gateway (HTTP API), SQS + DLQ, DynamoDB + Streams, SNS, 3 least-privilege
  IAM roles, CloudWatch alarms — `terraform fmt`/`validate` clean, Checkov clean (106 passed,
  18 explicitly justified skips), never applied
- Load/concurrency test script with real measured throughput
- Full documentation set: architecture, ADRs, security, reliability, observability,
  cost analysis, operations runbook, limitations, recruiter guide, interview questions
