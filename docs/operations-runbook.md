# Operations Runbook

> This runbook describes procedures for a deployed instance of this system. Nothing is
> currently deployed (`docs/deployment.md`) — this documents the intended operational
> process, written before deployment, not derived from real incident history.

## Alarm: `dlq-not-empty`

**Meaning**: at least one order failed processing `sqs_max_receive_count` times (default 3)
and was moved to `orders-dlq`. The order was NOT lost — it's sitting in the DLQ.

**Investigate:**
1. `aws sqs receive-message --queue-url <dlq-url> --max-number-of-messages 10`
2. Read the message body — it's the exact same JSON `process_order` failed on. Check
   CloudWatch Logs for that `order_id`/`correlation_id` (structured JSON logs make this a
   direct filter, see `docs/observability.md`) to see the actual exception.
3. Common causes: a genuine bug in `process_order` (fix, deploy, then replay — see below), a
   malformed message that should have been caught by `validate_order` but wasn't (fix the
   validation gap too, not just this one message), or a transient DynamoDB issue (check
   DynamoDB CloudWatch metrics for throttling).

**Replay** (after the root cause is fixed and deployed):
```bash
# Move each DLQ message back onto the main queue, then delete it from the DLQ.
aws sqs receive-message --queue-url <dlq-url> --max-number-of-messages 10 --attribute-names All
# For each message:
aws sqs send-message --queue-url <main-queue-url> --message-body '<body from above>'
aws sqs delete-message --queue-url <dlq-url> --receipt-handle '<handle from above>'
```
There is no automated replay script in this repo — DLQ messages represent failures that
deserve a human look before blindly resubmitting, per the investigate step above.

## Alarm: `process-order-errors`

**Meaning**: `process_order` is erroring at a rate that could indicate a systemic problem
(before individual messages have necessarily exhausted `maxReceiveCount` and hit the DLQ).

**Investigate**: CloudWatch Logs for `process_order`, filtered to `level: "ERROR"` in the
relevant time window. Check for a common `correlation_id` pattern (one bad batch) vs. spread
across many orders (systemic — check DynamoDB health, IAM permission changes, a bad deploy).

## Alarm: `validate-order-4xx-rate`

**Meaning**: a high rate of `400` responses — usually a client-side integration bug (a caller
sending malformed requests), not a system failure. Check API Gateway access logs
(`docs/observability.md`) for the request bodies causing rejections; the `errors` array in
each `400` response names the exact validation failure.

## Deployment rollback

Standard Lambda rollback: re-deploy the previous `source_code_hash` (Terraform tracks this —
`terraform apply` against a reverted commit redeploys the prior version). No blue/green or
canary deployment is configured for this project — see `docs/limitations.md`.
