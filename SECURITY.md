# Security Policy

See [`docs/security.md`](./docs/security.md) for the full breakdown of
implemented controls (Cognito JWT authentication and per-route scopes, verified
customer identity, owner-only order status, customer-scoped idempotency,
inventory read/admin separation, least-privilege IAM, encryption, structured
logging, separated operational alerting and notification failure/DLQ handling)
and remaining limitations / deliberate deferrals. See also
[ADR-005](docs/decisions/005-api-authentication-and-authorization.md) and
[ADR-006](docs/decisions/006-notification-reliability-and-alert-separation.md).

## Authentication and authorization status

Phase 8.1 implements the API security boundary:

- Cognito user pool, public app client without a secret, and resource server
  scopes (`orders:write`, `orders:read`, `inventory:read`).
- HTTP API JWT authorizer on all live routes:
  - `POST /sales/{sale_id}/orders` requires `orders:write`;
  - `GET /orders/{order_id}` requires `orders:read`;
  - `GET /sales/{sale_id}/inventory` requires `inventory:read`.
- The unauthenticated legacy `POST /orders` API route is removed.
- Customer identity is derived only from the verified API Gateway JWT
  `requestContext.authorizer.jwt.claims.sub`; request-body `customer_id` is
  rejected. Order status is owner-only, and customer-scoped idempotency
  prevents cross-customer key collisions.
- Inventory creation is moved to a direct-invocation-only admin Lambda with no
  API route; the public inventory Lambda is read-only.

**Operational alerting and notifications (Phase 8.2):** CloudWatch alarms
publish only to the dedicated encrypted `order-operations-alerts` SNS topic
(never customer notifications) and contain no customer PII. `alarm_notification_email`
is optional and empty by default — no subscription or email delivery is claimed
unless configured and manually confirmed. `notify` reports DynamoDB Streams
partial-batch failures by `SequenceNumber`, retries with an on-failure
`notification_dlq`, and delivers notifications at-least-once (never
exactly-once; downstream deduplication by `order_id` is required).

**Observability and stuck-order detection (Phase 8.3):** Terraform adds one
per-environment CloudWatch dashboard and 14 operational alarms (all still routed
only to `order-operations-alerts`), an access-log 429 metric filter with only an
`Environment` dimension, and EMF business metrics emitted by `place_order` /
`process_order` using only bounded `Environment` and optional `Outcome`
dimensions — no order, customer, or sale identifiers and no customer PII.
`scripts/check_stuck_orders.py` is read-only by default, never reads/projects
outbox payloads or customer fields, and publishes only count-only metrics with
an `Environment` dimension when `--publish-metrics` is passed; it has no
Terraform scheduler or IAM role, and monitoring is not live-AWS verified.

**Remaining limitation:** AWS WAF cannot be attached directly to an API Gateway
HTTP API. Native route throttling is configured, but production WAF protection
requires CloudFront+WAF or a REST API. The project has never been deployed to
AWS, so Cognito/JWT/IAM behavior, managed DynamoDB Streams retry/on-failure
delivery, SNS delivery, and email subscription confirmation are verified
statically and with mocked tests only.

## Reporting a vulnerability

This is a portfolio project with no live deployment (nothing is running — see
`docs/deployment.md`). If you find a genuine security issue in the code itself,
open an issue.

## Scope

No secrets, credentials, or real account IDs exist in this repository.
`terraform apply` has never been run against this configuration.
