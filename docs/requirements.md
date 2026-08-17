# Requirements

## Business problem

An order-intake system needs to accept orders reliably even when downstream processing is
briefly slow or unavailable, guarantee an order is never double-charged/double-fulfilled even
if the client retries, and give operations a clear signal (and a place to look) when something
genuinely can't be processed — rather than losing the order silently.

## Intended users

- End clients/services submitting orders via the HTTP API.
- Operations/on-call, via CloudWatch alarms and the DLQ (see
  [`docs/operations-runbook.md`](./operations-runbook.md)).

## Business goals

- Accept valid orders fast, reject invalid ones with a clear reason.
- Never create a duplicate order from a retried submission.
- Isolate a genuinely failing order so it doesn't block others, and surface it for
  investigation instead of dropping it.
- Notify downstream systems when an order is confirmed.

## Functional requirements

1. Validate order schema (customer, items, total — total must match the sum of items).
2. Enqueue valid orders; reject invalid ones synchronously with specific error messages.
3. Process queued orders idempotently (duplicate `order_id` → no-op, not a second record).
4. Move orders that fail processing to a dead-letter queue after repeated attempts.
5. Publish a notification when an order is confirmed.

## Nonfunctional requirements

- **Correlation IDs** threaded from the initial HTTP request through every log line across all
  three Lambdas, so one order's full trail is findable with one filter.
- **Least-privilege IAM**: each Lambda's role grants only the specific actions on the specific
  resources that function touches (`infrastructure/terraform/iam.tf`) — verified structurally
  by reading the Terraform, not by an automated test (IAM policy testing isn't in scope here).
- **No secrets in the repository.** Verified: `docs/security.md`.

## Assumptions and constraints

- No AWS account is deployed to for this project — verified with moto-mocked tests and
  `terraform validate`/Checkov, never `terraform apply`. See
  [`docs/deployment.md`](./deployment.md).
- The API has no authentication (`docs/security.md`) — a documented, deliberate scope
  boundary, not an oversight.
- Order total validation checks `sum(quantity * unit_price)` against the submitted `total`
  within a $0.01 tolerance — it does not compute tax, shipping, or discounts; those aren't
  modeled in this schema.
