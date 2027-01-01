# ADR-005: Cognito JWT authentication, verified customer identity, and owner-scoped API access

## Status

Accepted (Phase 8.1). Implementation only — never deployed to AWS.

## Context

The order-processing pipeline started as a legacy public order intake API
(`POST /orders` with `authorization_type = "NONE"`), then added the FlashRush
routes:

- `POST /sales/{sale_id}/orders` (transactional outbox order intake),
- `GET /orders/{order_id}` (customer order status), and
- `GET /sales/{sale_id}/inventory` (inventory read/write in one handler).

That left four security gaps:

1. **No authentication.** Any anonymous caller could submit orders, read
   inventory, and look up any order by ID (the order-status endpoint had no
   ownership check at all).
2. **Client-asserted identity.** Flash order payloads carried `customer_id`
   from the request body, so a caller could claim another customer's identity.
3. **Cross-customer idempotency collisions.** The idempotency table was keyed by
   `(sale_id, Idempotency-Key)` only. Two customers using the same client key
   for a sale shared one record, creating a cross-customer conflict and a
   potential information leak (replay returned the other customer's order ID
   and status for an identical payload).
4. **Over-privileged public inventory route.** The API-connected inventory
   Lambda held `dynamodb:PutItem` and accepted a `create_inventory` write
   operation, coupling an administrative write path to a public read route.

The application also needed to decide how to keep the HTTP API economically and
operationally simple (HTTP API, not REST API) while adding authentication and
request throttling.

## Decision

### Cognito user pool and public app client

`infrastructure/terraform/auth.tf` creates:

- **`aws_cognito_user_pool.customers`**: email username and auto-verified
  email, admin-only user creation (`allow_admin_create_user_only = true`), MFA
  `ON` with software-token MFA enabled, password policy (minimum 12 chars,
  upper/lower/number/symbol), 7-day temporary password validity, deletion
  protection `ACTIVE`.
- **`aws_cognito_user_pool_client.customers_app`**: public client
  (`generate_secret = false`, so no client secret is embedded or stored),
  explicit auth flows `ALLOW_USER_SRP_AUTH` and
  `ALLOW_REFRESH_TOKEN_AUTH`, OAuth code flow (`allowed_oauth_flows = ["code"]`),
  scopes `openid`, `email` plus the three custom resource-server scopes, a
  configurable callback URL (`cognito_callback_url`, default
  `http://localhost:3000/callback` development placeholder), token revocation
  enabled, access/id tokens valid 1 hour, refresh tokens valid 7 days with
  rotation and a 30-second retry grace period, and
  `prevent_user_existence_errors = "ENABLED"`.
- **`aws_cognito_resource_server.orders_api`**: identifier defaults to
  `flashrush-api` (`cognito_resource_server_identifier` variable) and defines
  scopes `orders:write`, `orders:read`, and `inventory:read`.

Cognito access tokens carry custom resource-server scopes using the fully
qualified form `<identifier>/<scope>`, for example
`flashrush-api/orders:write`. Terraform builds the route scope values from the
resource server identifier so the configured scopes match the token values.

### HTTP API JWT authorizer and route protection

`aws_apigatewayv2_authorizer.cognito_jwt` is a `JWT` authorizer with
`identity_sources = ["$request.header.Authorization"]`, issuer
`https://cognito-idp.<region>.amazonaws.com/<user-pool-id>`, and audience equal
to the public app client ID. API Gateway validates token signature, issuer,
audience, expiry, and required route scopes before invoking the Lambda.

All API routes require JWT authorization with a route-specific scope:

| Route | Lambda | Authorizer / scope | Notes |
|---|---|---|---|
| `POST /sales/{sale_id}/orders` | `place_order` | JWT, `<id>/orders:write` | Verified customer identity derived from token `sub` |
| `GET /orders/{order_id}` | `order_status` | JWT, `<id>/orders:read` | Owner-only response; unknown, non-owned, and legacy-unowned orders return identical `404` |
| `GET /sales/{sale_id}/inventory` | `inventory` | JWT, `<id>/inventory:read` | Read-only query handler |

The legacy public `POST /orders` route, its API Gateway integration, and its
availability-only Lambda invoke permission are removed. The legacy
`handlers.validate_order` code and the SQS→`process_order` processing path are
left intact internally (and covered by regression tests) so historical pipeline
behavior is preserved without exposing an unauthenticated public route.

### Native throttling and WAF limitation

The `$default` HTTP API stage sets configurable native route throttling via
`api_throttle_rate_limit` (default 50 requests/second) and
`api_throttle_burst_limit` (default 100 requests), both validated as positive
numbers. AWS WAF cannot be attached directly to an API Gateway HTTP API, so this
configuration deliberately does not attempt a direct WAF association. A
production deployment needing WAF managed rules or rate-based rules must put
CloudFront (with WAF) in front of the API or move to a REST API with a WAF
association; see `docs/security.md`.

### Verified customer identity in application code

`src/common/auth.py` extracts identity **only** from the API Gateway JWT
authorizer context at
`event.requestContext.authorizer.jwt.claims.sub`. It never reads identity from
the request body, arbitrary headers, or an unverified JWT payload.

`normalize_verified_subject` rejects non-strings, empty or whitespace-padded
values, values larger than 256 UTF-8 bytes, and ASCII control characters
(`< 0x20` and `0x7F`). Missing or malformed authorizer claims raise
`AuthenticationError` with a message that contains no raw claim or header
values. The HTTP handlers map this to `401 {"error":"unauthorized"}` and log
only a generic unauthenticated-request message with a correlation ID — never
the token, Authorization header, claims, or customer identity.

`validate_flash_order(payload, verified_subject)` rejects any request-body
`customer_id` with HTTP 400 and derives `FlashOrder.customer_id` from the
verified subject instead. It also rejects client-supplied prices, totals, and
order IDs, and unsupported fields, as before. The legacy
`validate_order(payload)` schema function is unchanged for the legacy internal
processing path.

### Order ownership and customer-scoped idempotency

New flash orders store the verified subject in both the existing `customer_id`
attribute and a dedicated `owner_subject` attribute. Outbox payloads retain
`customer_id` (set to the verified subject) for downstream compatibility with
`process_order` and `notify`.

Idempotency is scoped to `(sale_id, verified subject, Idempotency-Key)`:

- The table partition key remains `sale_id`; the range key is a deterministic
  derived value `v1:<sha256>` computed by
  `place_order.derive_idempotency_key` over the canonical JSON tuple
  `{"sale_id", "owner_subject", "client_idempotency_key"}` (sorted keys,
  compact separators, UTF-8). This avoids delimiter/concatenation ambiguity,
  yields a fixed 67-byte key, and prevents collisions across customers even
  when they choose the same client key.
- The idempotency record stores `client_idempotency_key`, `owner_subject`,
  `order_id`, `request_hash`, `created_at`, and `expires_at`. Replay/conflict
  handling also checks the stored `owner_subject`, so a legacy record lacking
  or mismatching the subject cannot be replayed.
- The canonical `request_hash` includes `sale_id`, the verified subject, and
  the normalized sorted items. A different subject, item, quantity, or sale
  produces a different digest and therefore an `idempotency_conflict` (`409`)
  if the same scoped record is reused.
- Orders and outbox events carry the derived idempotency key in
  `idempotency_key`; outbox `customer_id` remains the verified subject.
- The 24-hour `expires_at` TTL is intentionally preserved from ADR-004. No
  business requirement justified shrinking or extending it in this phase;
  DynamoDB TTL deletion remains best-effort and stored records remain
  authoritative until removed.

### Owner-only order status

`GET /orders/{order_id}` requires the verified JWT subject and compares it to
the order's stored `owner_subject`. Only an exact match returns the allowlisted
status view. Unknown orders, orders owned by another subject, and legacy
orders lacking `owner_subject` all return the same
`404 {"error":"order_not_found"}` response, so callers cannot distinguish
"not found" from "not yours". Internal fields (`customer_id`, `owner_subject`,
`correlation_id`, `idempotency_key`, `request_hash`, items, totals, outbox data)
remain excluded from the response, and `Cache-Control: no-store` is set on all
responses.

Legacy orders created before Phase 8.1 have no `owner_subject` and are not
publicly retrievable through the status API.

### Inventory read/admin separation

The inventory handler is split into two Lambdas and two IAM roles:

- **`src/handlers/inventory.py`** (`handlers.inventory.lambda_handler`): remains
  attached to `GET /sales/{sale_id}/inventory` and keeps read-side validation,
  pagination, and authoritative price lookup (`get_unit_prices`). Its
  `lambda_handler` rejects non-HTTP/direct events with `403
  {"error":"http_get_only"}` and non-`GET` HTTP methods with `405
  {"error":"method_not_allowed"}`. Its IAM role grants only
  `dynamodb:Query` and `dynamodb:GetItem` on the inventory table (plus own logs
  and X-Ray) — no write permission.
- **`src/handlers/inventory_admin.py`** (`handlers.inventory_admin.lambda_handler`):
  owns item validation, `create_inventory`, atomic conditional transaction
  writes, and conflict detection. It is not attached to any API Gateway route
  and has no API Gateway invoke permission. It accepts only a direct
  administrative payload with exactly
  `{"operation":"create_inventory","sale_id":...,"items":[...]}` (no extra
  fields), and rejects API-Gateway-shaped events (detected by HTTP event
  markers such as `version`, `routeKey`, `rawPath`, `headers`,
  `requestContext`, `httpMethod`, `body`) with `403
  {"error":"direct_invocation_only"}`. Its dedicated IAM role grants only
  `dynamodb:PutItem` on the inventory table (plus own logs and X-Ray),
  `reserved_concurrent_executions = 5`, and its own CloudWatch log group.
  Local seed tooling invokes this handler directly as a trusted admin call.

### Local harness and Locust auth emulation

The local Moto harness (`scripts/local_api_server.py`) emulates the API Gateway
JWT authorizer for protected routes. Local clients send
`Authorization: Bearer local:<subject>`; the harness validates the subject with
`normalize_verified_subject` and synthesizes an API-Gateway-shaped
`requestContext.authorizer.jwt` object containing `sub`, `token_use`, `scope`,
`client_id`, `aud`, `iss`, and `scopes` for the three resource-server scopes.
The real handlers still read identity only from that synthesized
`claims.sub`. Missing or malformed local headers return `401
{"error":"unauthorized"}` before the handler runs. Route dispatch also passes
the route's required scope to the local authorizer and refuses dispatch if the
synthesized token's scope set lacks it; because local test tokens are always
granted all three scopes, this exercises the route-to-scope mapping locally but
does not emulate per-token scope restriction (the production mapping is pinned
by Terraform static tests). Local control routes (`_local/*`) and inventory
seeding are not part of the deployed API.

Locust scenarios send a synthetic local-only bearer token per attempt and use
the same subject for the order POST, duplicate replay, ambiguous-timeout retry,
and all status polls. Payloads omit `customer_id`; auth headers and subjects are
never logged.

## Alternatives considered

- **API Gateway IAM authorization (SigV4).** Rejected for customer-facing
  access: it requires AWS credentials in client applications, which is a poor
  fit for a browser/mobile storefront and leaks long-lived credentials.
- **API keys or a shared static bearer token.** Rejected: no per-customer
  identity, no ownership model, and awkward rotation/revocation.
- **Lambda authorizer.** Rejected for this phase: API Gateway's native JWT
  authorizer validates Cognito tokens and scopes without a per-request
  authorizer invocation, reducing cost and latency.
- **Keeping `customer_id` in the request body with validation "matching" the
  token.** Rejected: still invites client-controlled identity bugs; rejecting
  the field outright makes the verified token subject the only identity source.
- **Scoping idempotency by concatenated string keys.** Rejected: ambiguous
  delimiters and variable-length keys; canonical JSON + SHA-256 is
  deterministic, collision-safe against structural ambiguity, and fixed-size.
- **Returning `403` for a non-owned order.** Rejected: would let a caller probe
  whether an order ID exists. Identical `404` for unknown and non-owned orders
  avoids that oracle.
- **Leaving `create_inventory` on the public read Lambda.** Rejected: a public
  route should not hold write privileges or expose administrative operations.

## Consequences

- Every live API route requires a Cognito-issued JWT with the matching scope;
  the legacy public `POST /orders` endpoint no longer exists in Terraform.
- Customer identity for new flash orders is always the verified token `sub`;
  request bodies asserting `customer_id` fail with HTTP 400.
- Two customers may safely reuse the same `Idempotency-Key` for the same sale;
  their idempotency records are independent, and a same-key conflict cannot
  expose another customer's order.
- Order status is owner-only; legacy unowned orders are intentionally
  inaccessible through the status API.
- The read inventory Lambda has no write permissions; inventory creation is a
  direct-invocation-only admin function with its own least-privilege role.
- Native throttling limits abuse at the route level, but WAF is still absent
  and requires CloudFront or a REST API in a future phase.
- Remaining limitations are documented in `docs/security.md`: no real AWS
  deployment, no IAM policy simulation, default localhost OAuth callback,
  no Cognito hosted UI/domain/self-signup, no per-user throttling, and the
  inventory admin function trusts IAM-restricted direct invocation rather than
  application-level admin authentication.
