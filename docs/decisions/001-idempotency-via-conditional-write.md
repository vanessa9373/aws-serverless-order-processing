# ADR-001: Idempotency via DynamoDB conditional writes, not a separate dedup table

## Status
Accepted

## Context
SQS is at-least-once delivery — a message can be redelivered (client retry, Lambda timeout
after partial success, network blip) and must not create a duplicate order.

## Decision
`process_order.process_single_order` writes with
`ConditionExpression="attribute_not_exists(order_id)"` (`src/handlers/process_order.py`). A
duplicate `order_id` fails that condition; the handler catches
`ConditionalCheckFailedException` specifically and treats it as a successful no-op
("duplicate", not an error), so the message gets deleted from the queue rather than retried
forever.

## Alternatives considered
- **Separate "processed IDs" dedup table, checked before writing to the real orders table.**
  Rejected: two writes instead of one, and a race window between the check and the write that
  the conditional-write approach doesn't have — DynamoDB's conditional write is atomic, a
  read-then-write is not.
- **SQS FIFO queue with `MessageDeduplicationId`.** Considered. SQS FIFO's dedup window is 5
  minutes — it would not catch a duplicate submitted after that window (a client retrying an
  hour later because they lost the response). The DynamoDB conditional write has no time
  window; the order_id itself is permanently unique. FIFO also caps throughput more than a
  standard queue, which this design doesn't need.

## Consequences
- A caller who submits an `order_id` they made up themselves and got right (rather than
  letting `validate_order` generate a UUID) can never accidentally create two orders under
  that ID — this is what makes SQS's at-least-once delivery safe to build on without also
  building a distributed lock.
- `process_single_order` returns a plain string (`"created"` / `"duplicate"`) rather than
  raising on the duplicate case — tested directly in
  `tests/integration/test_pipeline.py::test_duplicate_order_is_idempotent`.
