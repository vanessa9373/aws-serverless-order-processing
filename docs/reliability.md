# Reliability and Disaster Recovery

## Failure handling implemented (verified, not just designed)

- **Retry + DLQ**: `sqs_max_receive_count = 3` by default (Terraform variable), verified against
  a `maxReceiveCount = 2` test configuration in
  `tests/integration/test_pipeline.py::test_processing_failure_triggers_retry_then_dlq` — a
  message that always fails is redelivered exactly `maxReceiveCount` times, then moved to the
  DLQ, never lost.
- **Partial batch failure isolation** (ADR-002): one bad order in a 10-message batch doesn't
  force redelivery of the other 9.
- **Idempotent processing** (ADR-001): redelivery (from retries, from DLQ replay, from a
  client's own retry) never creates a duplicate order record.
- **DLQ alarm**: `aws_cloudwatch_metric_alarm.dlq_not_empty` fires on any DLQ message —
  operations finds out promptly instead of a DLQ silently accumulating.

## Failure replay procedure

See [`docs/operations-runbook.md`](./operations-runbook.md) for the step-by-step DLQ replay
process.

## What's a single point of failure today, and why that's an accepted trade-off

- **Single region.** No cross-region replication for SQS, DynamoDB, or SNS. This project is
  scoped to demonstrate the processing pipeline's correctness, not multi-region DR — that's a
  distinct, larger topic covered by a separate flagship project (`aws-warm-standby-dr`) rather
  than duplicated here.
- **No API Gateway custom domain / WAF.** Out of scope for what this project demonstrates.

## What would need to be true before calling this production-ready

- A real DLQ replay drill against a deployed environment (this repo has never been deployed —
  see `docs/deployment.md`), not just the moto-verified redrive mechanics.
- Load testing at realistic production volume, not the in-process concurrency test in
  `scripts/load_test.py` (see `docs/limitations.md`).
- The authentication gap in `docs/security.md` closed.
