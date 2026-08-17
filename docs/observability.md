# Monitoring and Observability

## Implemented

- **Structured JSON logs** (`src/common/logging_utils.py`) — every log line is a single JSON
  object with `timestamp`, `level`, `message`, and (when available) `correlation_id` and
  `order_id`. CloudWatch Logs Insights can filter one order's entire trail across all three
  Lambdas with a single `correlation_id` query.
- **Correlation IDs**: generated in `validate_order` if the client doesn't supply one via the
  `x-correlation-id` header, threaded through the SQS message body, and read back out in
  `process_order` and `notify` — verifiable by reading `src/handlers/*.py`.
- **X-Ray tracing** enabled on all three Lambdas (`tracing_config { mode = "Active" }` in
  `infrastructure/terraform/lambda.tf`) — end-to-end trace across the pipeline once deployed.
- **CloudWatch alarms** (`infrastructure/terraform/cloudwatch.tf`): DLQ non-empty,
  `process_order` error rate, API Gateway 4xx rate — all wired to the SNS notifications topic.
- **API Gateway access logs** with correlation-relevant fields (`requestId`, `routeKey`,
  `status`, `integrationErrorMessage`).

## Not implemented

- No CloudWatch dashboard definition (Terraform doesn't include an `aws_cloudwatch_dashboard`
  resource) — the alarms exist, a curated dashboard view doesn't yet.
- No log-based metric filters beyond the alarms already listed.
