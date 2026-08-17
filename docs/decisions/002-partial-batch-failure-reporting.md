# ADR-002: SQS partial-batch-failure reporting, not whole-batch retry

## Status
Accepted

## Context
`process_order` receives up to 10 messages per invocation (`batch_size = 10` in
`infrastructure/terraform/lambda.tf`). If one order in that batch fails (e.g., the forced-
failure test SKU, or a real transient DynamoDB error) and the Lambda's default behavior of
"any exception fails the whole batch" is left in place, the other 9 successfully-processed
orders would be redelivered and reprocessed too — wasted work, and closer to hitting
`maxReceiveCount` on messages that never actually failed.

## Decision
`process_order.lambda_handler` catches failures per-record and returns
`{"batchItemFailures": [{"itemIdentifier": message_id}, ...]}`, listing only the messages that
actually failed (`src/handlers/process_order.py`). The event source mapping declares
`function_response_types = ["ReportBatchItemFailures"]` (`infrastructure/terraform/lambda.tf`)
— required for AWS to honor this response shape at all; without it, Lambda ignores
`batchItemFailures` and falls back to whole-batch semantics regardless of what the function
returns.

## Alternatives considered
- **Whole-batch failure (raise on any error).** Rejected for the reason above — it punishes
  successfully-processed messages in the same batch.
- **`batch_size = 1`.** Would sidestep the batching problem entirely, but at the cost of
  10x more Lambda invocations for the same order volume — worse cost and worse throughput for
  no correctness benefit once partial-batch-failure reporting is in place.

## Consequences
- `tests/integration/test_pipeline.py::test_duplicate_order_is_idempotent` sends a 2-message
  batch and asserts `batchItemFailures == []` for both — proving a duplicate isn't reported as
  a failure (it's a successful no-op, see ADR-001), not just that single-message batches work.
- Any *new* failure mode added to `process_single_order` in the future needs to raise
  `ProcessingFailure` (not some other exception silently swallowed) to be retried correctly —
  `lambda_handler`'s bare `except Exception` clause does catch and report unexpected errors
  too, but that's a safety net, not a substitute for raising the right exception type.
