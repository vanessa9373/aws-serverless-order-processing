# Local Load Testing

Phase 7 adds a local-only load-testing harness for FlashRush. It drives the
real Lambda handler code behind a loopback HTTP server with Moto emulating
DynamoDB, SQS, and SNS inside the same process. The goal is to demonstrate
order-intake and inventory correctness under concurrent purchases - in
particular, that inventory is never oversold - without deploying anything to
AWS.

**These measurements are for the local Moto harness on this machine only.
They are not AWS Lambda, API Gateway, SQS, or DynamoDB throughput or capacity
numbers.** No AWS deployment or benchmark was performed.

## Components

| File | Purpose |
|---|---|
| `scripts/local_api_server.py` | Loopback-only standard-library HTTP server with in-process Moto topology, real handler invocations, synthetic stream delivery, SQS polling, and local control endpoints. |
| `scripts/seed_inventory.py` | Seeds one SKU through the real inventory admin handler (`handlers.inventory_admin`); refuses to reset existing stock. |
| `scripts/verify_inventory.py` | Queries the running harness and checks inventory, order, and idempotency invariants against actual DB state. |
| `loadtests/locustfile.py` | Locust `HttpUser` scenarios A/B/C/D, load profiles, bounded/backoff polling, local fault-injection arming, and JSON/console summaries. |
| `requirements-loadtest.txt` | Development/load-test dependencies (includes `requirements.txt` plus Locust). |
| `tests/integration/test_local_harness.py` | Harness, lifecycle, concurrency, verification, and CLI tests. |
| `tests/unit/test_locustfile.py` | Scenario, configuration, response validation, timeout, and reporting tests (skipped locally when Locust is not installed; required and enforced in CI). |

The `/_local/*` endpoints exist only on this local server process. They are
not part of the Terraform or API Gateway topology.

## Installation

Locust is intentionally kept out of `requirements.txt` and the Lambda package,
and kept in `requirements-loadtest.txt`. The CI `test` job installs that file
and enforces Locust test execution. Install the load-test environment in a
development virtual environment:

```bash
python -m venv .venv
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
# macOS/Linux:        source .venv/bin/activate
pip install -r requirements-loadtest.txt
```

`requirements-loadtest.txt` contains:

```text
-r requirements.txt
locust==2.48.0
```

## Starting the local harness

Start the harness in a terminal. Moto state lives inside this process, so all
seeding, load traffic, and verification must talk to the running server.

```bash
python scripts/local_api_server.py --port 8000
```

It listens on `http://127.0.0.1:8000` by default. Useful options:

```text
--host 127.0.0.1                 loopback only
--port 8000                      HTTP port
--region us-east-1               mock AWS region
--visibility-timeout 120         orders SQS visibility timeout (seconds)
--max-receive-count 3            orders SQS redrive maxReceiveCount
--poll-interval 0.01             idle pipeline poll interval (seconds)
--log-level WARNING              handler/server logging level
```

State resets when the process stops. To stop it gracefully:

```bash
# PowerShell
Invoke-RestMethod -Method Post http://127.0.0.1:8000/_local/shutdown
# or curl
curl -X POST http://127.0.0.1:8000/_local/shutdown
```

The server acknowledges `202 {"status": "shutting_down"}` and then shuts down
its HTTP server and background pipeline thread. `Ctrl+C` also shuts it down.

### How the harness emulates the async pipeline

The HTTP routes invoke the real Lambda handlers with API Gateway-shaped events:

- `POST /sales/{sale_id}/orders` -> `place_order.lambda_handler` (returns
  `202` for a newly queued order immediately).
- `GET /orders/{order_id}` -> `order_status.lambda_handler`.
- `GET /sales/{sale_id}/inventory` -> `inventory.lambda_handler`.

### Local authentication emulation

The three live API routes are protected in Terraform by the Cognito JWT
authorizer (ADR-005). The local harness emulates that boundary so the real
handlers' verified-identity and ownership logic is exercised without AWS:

- Local clients send `Authorization: Bearer local:<subject>` on protected
  routes. The harness validates `<subject>` with the same
  `common.auth.normalize_verified_subject` rules and synthesizes an
  API-Gateway-shaped `requestContext.authorizer.jwt` object (`claims.sub`,
  `token_use`, `scope`, `client_id`, `aud`, `iss`, and `scopes` for
  `flashrush-api/orders:write`, `flashrush-api/orders:read`, and
  `flashrush-api/inventory:read`).
- The real handlers still read identity only from the synthesized
  `requestContext.authorizer.jwt.claims.sub`; they never trust the raw
  `Authorization` header or request body. Missing or malformed local auth
  headers produce `401 {"error":"unauthorized"}` before the handler runs.
- Order status is owner-only: the same subject must be used for the order POST
  and its `GET /orders/{order_id}` polling, and a different subject receives
  the identical `404` used for unknown orders.
- The local-only bearer scheme exists only in `scripts/local_api_server.py`;
  the production Terraform configuration expects Cognito-issued JWTs.

Locust sends a synthetic local-only bearer token per attempt (via
`_local_auth_headers`), includes no `customer_id` in request bodies, and reuses
the same subject for the initial POST, duplicate replay, ambiguous-timeout
retry, and all status polls for that attempt. Auth headers and subjects are not
logged.

An order write is only committed after `place_order`'s DynamoDB transaction
succeeds; the order starts `queued`, not reserved. A background pipeline
thread then emulates the AWS managed integrations that Moto does not provide:

1. Committed `orders` and `outbox` table writes are converted into synthetic
   DynamoDB Streams events (using the table's configured stream view type) and
   delivered to the real `notify` / `outbox_publisher` handlers.
2. `outbox_publisher` publishes `ORDER_QUEUED` events to the mocked orders SQS
   queue.
3. The pipeline receives messages from that queue and invokes the real
   `process_order` handler with a structured SQS batch event. Successful
   messages are deleted; failed messages are left for retry/redrive.
4. `process_order` atomically reserves inventory or rejects the order and
   updates the order status. Committed status changes produce synthetic
   `MODIFY` stream events for `notify`.

Synthetic stream events are generated only after successful backend commits,
not read from Moto's stream buffer (which can contain writes from rolled-back
transactions). Because Moto's in-process DynamoDB backend loses concurrent
updates inside `transact_write_items`, the harness serializes individual
mocked AWS backend operations with a shared re-entrant lock. HTTP requests and
handler code still run concurrently; the lock is a local emulation detail,
not FlashRush production behavior.

Lock waiters are queued and woken one at a time, and the background pipeline
thread gets priority over HTTP request threads so high-rate status polling at
high user counts cannot starve async order processing. The server also limits
concurrent HTTP handler execution to a small fixed number of request threads
(8); additional connections wait in the kernel/HTTP backlog. These choices
only change local harness scheduling - handler code, validation, transactions,
and emulated atomicity are unchanged.

Moto's `transact_write_items` also deep-copies every touched table for
rollback, and Moto's model registry plus unused DynamoDB stream-shard history
retain those snapshots indefinitely during one mock session. At load-test
volume that causes runaway memory growth. While a harness is active, it
temporarily bypasses that unused Moto model registry and stream-shard history
(the harness emits its own synthetic events), then restores both Moto hooks
and clears mock state when the harness stops. This keeps memory bounded while
still running the real handlers and transaction logic.

Local control endpoints:

| Method and path | Purpose |
|---|---|
| `GET /_local/health` | Server status, pipeline counters, and current fault-injection status. |
| `POST /_local/inventory` | Seed inventory through the real inventory admin handler (`handlers.inventory_admin` `create_inventory` operation); existing inventory returns `409`. |
| `GET`/`POST /_local/verify` | Run inventory/order/idempotency verification against current Moto state. |
| `GET /_local/stats` | Pipeline counters (stream events, outbox/notify/SQS batches, failures). |
| `GET`/`POST /_local/faults` | Inspect or arm the loopback-only `drop_order_response_after_commit` fault. |
| `POST /_local/shutdown` | Graceful process shutdown. |

`POST /_local/faults` accepts `{"mode": "drop_order_response_after_commit",
"count": N}`. Only a successful new-order commit (HTTP `202` from the real
handler) consumes one fault: the order, idempotency record, and outbox row have
already committed, but the harness closes the connection without sending the
HTTP response. Duplicate replays (`200`), validation failures, and other
requests behave normally. `count: 0` disarms the fault. This control route
exists only in the local Python server; it is not present in Terraform or API
Gateway, and normal behavior is unchanged when the fault is not armed or after
the configured count is consumed.

## Seeding inventory

The Locust file seeds its own sale automatically before starting attempts, using
a default unique sale ID of `sale-<run-id>`. To seed a sale ahead of time for
manual HTTP calls or for the verification CLI:

```bash
python scripts/seed_inventory.py \
  --sale-id sale-demo \
  --sku SKU-1 \
  --stock 50 \
  --unit-price 19.99 \
  --base-url http://127.0.0.1:8000
```

- Calls `POST /_local/inventory`, which invokes the real
  `inventory_admin.lambda_handler` `create_inventory` operation directly (not
  the read-only `inventory` API Lambda).
- Existing inventory is never overwritten or reset: a second seed for the same
  sale/SKU returns HTTP `409` and the script refuses with exit code `1`.
- `--base-url` defaults to `$FLASHRUSH_LOCAL_URL` or
  `http://127.0.0.1:8000`. Non-loopback URLs are rejected.
- Exit codes: `0` seeded, `1` failure/conflict, `2` usage/unreachable harness.
- Use a new `--sale-id` or new `--run-id` for each independent run.

## Locust scenarios

Choose exactly one scenario with `--scenario` or by naming a Locust user class.
If neither is supplied, scenario A (`unique`) is used.

| Scenario | Alias | Locust user class | Behavior |
|---|---|---|---|
| Unique purchases (A) | `unique` / `a` | `UniquePurchaseUser` | Each attempt uses a unique synthetic customer subject (local bearer auth) and idempotency key, quantity 1. POST (no body `customer_id`) expects HTTP `202`, `duplicate=false`, `status=queued`; records `order_id` server response, then polls `GET /orders/{order_id}` with the same subject until a terminal status or timeout. Never treats HTTP `202` as reserved. |
| Duplicate requests (B) | `duplicate` / `b` | `DuplicatePurchaseUser` | Sends a new order with unique payload/key and subject, then replays the identical payload, `Idempotency-Key`, and subject. Requires HTTP `200`, `duplicate=true`, and the same `order_id` on replay. Only one logical order is expected; then polls that order to terminal as the same owner. |
| Order status polling (C) | `status` / `c` | `OrderStatusPollUser` | Creates setup order(s), then polls `GET /orders/{order_id}` as the order's owner for a bounded duration. Valid statuses succeed; unexpected `404`/`5xx` and invalid payloads are reported separately. |
| Ambiguous timeout recovery (D) | `recovery` / `d` / `ambiguous-timeout` / `duplicate-recovery` | `AmbiguousTimeoutRecoveryUser` | Generates one payload, `Idempotency-Key`, and subject; POSTs once, and on a transport timeout/disconnect or ambiguous HTTP `503` retries the exact same payload/key/subject (never a new key or subject) up to `--recovery-retries` times. Recovery requires HTTP `200` with `duplicate=true` and the same `order_id` as any earlier response; the recovered order is then polled to a terminal state as the same owner. Initial timeout/disconnect/503 counts, successful duplicate recoveries, retries, and unrecovered failures are recorded separately. Initial failed client responses are preserved in Locust/HTTP failure stats. |

Valid order statuses are `queued`, `confirmed`, `rejected_out_of_stock`, and
`rejected_price_changed`. Terminal statuses are `confirmed`,
`rejected_out_of_stock`, and `rejected_price_changed`. Any `POST` response or
status response that violates these contracts counts as a failure and marks the
run failed. In scenario C, the polling session is bounded by
`--status-poll-duration`. If the order never reaches a terminal status before
that window ends, the attempt is counted as a poll timeout and fails the
`no_poll_timeouts` check. End-of-run DB verification still requires created
orders to reach terminal states, so increase `--status-poll-duration` if the
local Moto pipeline is still draining during that window.

Scenario D is local-harness-only: the `duplicate-recovery` profile arms
`drop_order_response_after_commit` for the run's attempt count so each initial
POST commits server-side and its HTTP response is deliberately dropped; the
client must recover by replaying the same key. Initial client failures remain
visible in `http.failed_responses` and the Locust error report and therefore
keep `no_http_failed_responses` and the overall run verdict false even when
every ambiguity is subsequently recovered (Locust also exits nonzero because
the failed requests remain recorded). Recovery progress itself is reported
separately: `no_unrecovered_failures`, `all_ambiguous_requests_recovered`, and
`recovery_counts_consistent` show whether all ambiguous attempts recovered to
a duplicate response and terminal order. Server-side committed orders are
reported separately from HTTP `202` acceptance, and DB verification checks
logical expected orders (accepted `202` orders plus recovered duplicate
orders) against actual DynamoDB state.

Only single-process Locust runs are supported; `--master`/`--worker` are
rejected. Host/base URLs for Locust and both CLI scripts must be plain `http`
loopback URLs: hostname `127.0.0.1` or `localhost`, no credentials, no path
(other than empty or `/`), no query/fragment, and a valid port when supplied.
`https`, non-loopback hosts, and `::1` are rejected. Proxy environment variables
are bypassed for local requests.

## Profiles and options

Profiles control users, spawn rate, and total purchase attempts. The default is
`smoke`; nothing defaults to thousands of concurrent users.

| Profile | `--load-profile` | Max users | Spawn rate | Total attempts | Scenario / polling / fault |
|---|---|---:|---:|---:|---|
| Smoke | `smoke` | 25 | 10/s | 100 | A `unique`, fixed polling |
| Test 1 | `test1` | 50 | 10/s | 500 | A `unique`, fixed polling |
| Test 2 | `test2` | 100 | 20/s | 1,000 | A `unique`, fixed polling |
| Test 3 | `test3` | 200 | 25/s | 2,500 | A `unique`, fixed polling |
| Final | `final` | 200 | 25/s | 5,000 | A `unique`, fixed polling |
| Submit only | `submit-only` | 200 | 25/s | 2,500 | A `unique`, no status polling |
| Submit + poll | `submit-poll` | 50 | 10/s | 500 | A `unique`, exponential backoff polling |
| Duplicate recovery | `duplicate-recovery` | 25 | 5/s | 100 | D `recovery`, backoff polling, arms `drop_order_response_after_commit` |
| Status only | `status-only` | 100 | 20/s | 1,000 | C `status`, fixed polling |

The focused profiles separate submission from status polling and scale
ambiguity recovery independently from the 200-user mixed polling runs.
`submit-poll` and `duplicate-recovery` poll with a base sequence of
`0.5s -> 1s -> 2s -> 4s` (repeating `4s`) with ±20% jitter; each sleep is also
clamped to the remaining `--poll-timeout`. `submit-only` never polls status
during an attempt; end-of-run DB verification still waits up to
`--verify-wait` for pipeline drain.

Locust's `-u` / `--users` and `-r` / `--spawn-rate` override the profile values
when given. `--attempts` overrides total purchase attempts (in scenario B, each
attempt is one logical order plus its duplicate replay; in scenario C, each
attempt creates one setup order and runs one bounded polling session; in
scenario D, each attempt is one payload/key that may need same-key recovery).

Relevant custom options:

```text
--load-profile smoke|test1|test2|test3|final|submit-only|submit-poll|duplicate-recovery|status-only
                                               default: smoke
--scenario unique|duplicate|status|recovery    default: profile default, otherwise unique
                                               aliases: a/b/c/d, ambiguous, ambiguous-timeout, duplicate-recovery
--poll-strategy fixed|backoff|none             default: profile value, otherwise fixed
--recovery-retries <int>                       default: 5 (scenario D)
--recovery-retry-interval <seconds>            default: 0.5 (scenario D)
--fault-injection none|drop_order_response_after_commit
                                               default: profile value (armed by duplicate-recovery)
--run-id <id>                                  default: UTC timestamp + random suffix
--sale-id <id>                                 default: sale-<run-id>
--sku <sku>                                    default: SKU-1
--inventory <int>                              default: 50 (seeded for --sku)
--unit-price <decimal>                         default: 19.99
--attempts <int>                               default: profile attempts
--poll-timeout <seconds>                       default: 30
--poll-interval <seconds>                      default: 0.5
--status-poll-duration <seconds>               default: 1.0 (scenario C)
--request-timeout <seconds>                    default: 30
--verify-wait <seconds>                        default: 15 (0 disables)
--summary-json <path>                          optional JSON summary output
```

`--request-timeout` defaults to 30 seconds because the single-process local
Moto harness can show multi-second tail latency when 100+ Locust users contend
for the serialized backend. This does not relax correctness checks: a request
that still exceeds the timeout is reported as an HTTP/status failure and fails
the run. `--fault-injection` is rejected outside scenario D; the
`duplicate-recovery` profile arms it for `--attempts` initial order posts
without a test route on the deployment side.

### Running scenarios

With the harness running on port 8000:

```bash
# Smoke, scenario A, Locust CSV + custom summary JSON
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 \
  --load-profile smoke --scenario unique \
  --csv results/smoke --summary-json results/smoke-summary.json

# Scenario B duplicate replay, explicit class selection
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 \
  DuplicatePurchaseUser --attempts 100 --run-id dup-demo \
  --summary-json results/dup-summary.json

# Scenario C bounded status polling
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 \
  --scenario status --attempts 10 --status-poll-duration 2 \
  --summary-json results/status-summary.json

# Scenario D: duplicate recovery with loopback fault injection
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 \
  --load-profile duplicate-recovery --attempts 10 \
  --summary-json results/recovery-summary.json

# Submit without status polling, then poll separately with backoff
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 --load-profile submit-only \
  --summary-json results/submit-only-summary.json
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 --load-profile submit-poll \
  --summary-json results/submit-poll-summary.json

# Status-only profile
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 --load-profile status-only \
  --summary-json results/status-only-summary.json

# Larger profile (still local Moto only)
python -m locust -f loadtests/locustfile.py --headless \
  -H http://127.0.0.1:8000 \
  --load-profile test1 --scenario unique \
  --csv results/test1 --summary-json results/test1-summary.json
```

Each Locust run seeds a fresh sale by default, so runs do not interfere. If you
reuse `--sale-id`/`--run-id`, seeding fails with a clear `409` refusal rather
than resetting stock.

## CSV and summary output

Locust's `--csv results/<prefix>` writes:

- `<prefix>_stats.csv` - per-endpoint and aggregate request counts, failure
  counts, median/average/min/max response times, requests/s, and percentiles.
- `<prefix>_stats_history.csv` - periodic stats snapshots.
- `<prefix>_failures.csv` - failed request details (header only when none).
- `<prefix>_exceptions.csv` - uncaught exceptions (header only when none).

Generated results are ignored by git (`results/*`, with `results/.gitkeep`
tracked as the placeholder). Use `--csv-full-history` if you want every stats
history row.

At the end of a run the locustfile prints a summary and optionally writes
`--summary-json`. The summary separates these things that should not be
conflated:

1. **HTTP acceptance** (`http_acceptance`): `orders_created` (HTTP `202`
   accepted new orders), `duplicate_replays_verified`,
   `post_failures`, `duplicate_replay_failures`, and `expected_order_count`
   (logical orders the client can assert server-side: accepted `202` orders
   plus scenario D recovered duplicate orders). `orders_created` is never
   equated with DynamoDB committed orders.
2. **Ambiguous recovery** (`ambiguous_recovery`): `initial_ambiguous_requests`
   broken down into `initial_timeout_failures`,
   `initial_transport_disconnects`, and `initial_ambiguous_503_responses`;
   total `ambiguous_http_requests`; `recovery_retry_requests`;
   `successful_duplicate_recoveries`; `recovered_orders`;
   `recovered_ambiguous_http_failures`; `retry_transport_failures`;
   `retry_ambiguous_503_responses`; and `unrecovered_failures` /
   `recovery_failures`. Initial failed requests stay in `http.failed_responses`.
3. **Async processing** (`async_processing`): claimed/completed/in-flight
   attempts, `poll_timeouts`, `status_poll_failures`, invalid responses,
   unexpected `404`/`5xx`, unexpected errors, and remaining
   `unfinished_orders` / `unfinished_queued_orders` (with counts) reported by
   the harness verification endpoint.
4. **Final outcomes** (`final_outcomes`): DB-verified order counts from
   `/_local/verify`: total, `server_committed_orders`, `terminal_orders`,
   `confirmed`, `rejected_out_of_stock`, `rejected_price_changed`, and
   `queued`, plus client-observed attempt outcomes.

Top-level `http` includes total requests, successful/failed HTTP responses,
throughput, average/median/P95 latency, and per-endpoint latency. Every JSON
summary includes `"local_harness_only": true` and a warning that the numbers
are not deployed AWS throughput. Scenario D summaries also include
`fault_injection_response` (the initial arming response) and
`fault_injection_status` (the post-run `GET /_local/faults` snapshot) when the
harness fault was armed. When fault injection is configured, the
`fault_injection_exercised` check requires that the harness reports
`drop_order_responses_injected == attempts` and that initial ambiguous requests
were actually recorded; a run whose injection never fired cannot pass by
accepting ordinary HTTP `202` responses.

The coordinator only ends the run after all claimed attempts have completed
and are no longer in flight (or it aborts and fails the run if no progress is
made). Before final verification, the summary polls `/_local/verify` for up to
`--verify-wait` seconds while verification still reports unfinished or queued
orders in the database, giving the local asynchronous pipeline time to finish
draining. This avoids a verification race at the end of the run without hiding
poll timeouts that already occurred. Set `--verify-wait 0` to disable the drain
wait. A run exits `0` only if all checks pass (`http` including zero failed
client responses, async drains, no timeouts or unexpected errors, consistent
recovery counts with no unrecovered failures, fault injection actually
exercised when armed, and DB inventory verification).
Recovered scenario D ambiguities are still reported as `no_unrecovered_failures`
and `all_ambiguous_requests_recovered`, but the preserved initial client
failures keep `no_http_failed_responses` false and the process exit code at
`1`; post-drain DB correctness never upgrades a failed client run to success.

## Interpreting latency and throughput

- HTTP latency here is loopback HTTP + real handler code + in-process Moto
  backend under the harness lock. It does not include API Gateway, network
  round trips, AWS Lambda cold starts, real SQS/DynamoDB/SNS latency, IAM
  evaluation, throttling, or service quotas.
- Scenario A/B/C/D throughput counts **all HTTP requests**, including repeated
  order-status polls and scenario D retries. It is not an order-processing
  rate. For example, the recorded smoke run below made 491 HTTP requests for
  100 orders (100 `POST`s plus 391 status polls), and the Test 2 run made
  10,600 HTTP requests for 1,000 orders. In scenario D an injected dropped
  response is a failed HTTP request in the client stats even when the same-key
  retry recovers the order; the initial client failures are intentionally not
  erased or converted to successes.
- Moto runs in a single Python process with a shared lock around each mocked
  AWS operation. That deliberately trades parallelism for deterministic
  concurrency safety in the emulator and makes local throughput strongly
  machine-dependent. Do not extrapolate these numbers to AWS capacity.
- The `POST` response `202` only means the order and outbox event were
  committed as `queued`. Backend completion is asynchronous and eventual: a
  client timeout or failed status poll does not prove the order was not
  committed or later finalized. A confirmed reservation is only known from
  terminal order status and end-of-run inventory verification, which is
  reported separately from Locust's client-side exit status.

## Verifying inventory

Verification reads actual Moto state inside the running harness process through
`POST /_local/verify` (or `GET /_local/verify?sale_id=...`). It never reads
separate local files or assumes state from another process. The CLI:

```bash
python scripts/verify_inventory.py \
  --sale-id sale-demo \
  --sku SKU-1 \
  --expected-order-count 100 \
  --wait-seconds 30 \
  --poll-interval 0.5

python scripts/verify_inventory.py \
  --sale-id sale-demo \
  --expected-order-id <order-id-1> \
  --expected-order-id <order-id-2> \
  --expected-orders-file results/expected-orders.txt \
  --base-url http://127.0.0.1:8000 --json
```

Checks include:

- Inventory exists for the sale/SKU and `available >= 0`, `reserved >= 0`.
- `available + reserved == total_stock` for each SKU.
- Confirmed order quantities match reserved quantities per SKU.
- No double reservation / no confirmed orders exceeding stock.
- No duplicate idempotency key creates a second logical order, and idempotency
  records point to the order IDs they claim.
- Expected order IDs exist and are in terminal states.
- All orders for the sale are terminal; any still-queued orders are reported in
  `unfinished_queued_orders`.
- Optional expected order count matches the number of stored orders.

CLI exit codes: `0` all checks pass, `1` verification failure/not found, `2`
usage or unreachable harness. `--json` prints the full result. `--base-url`
defaults to `$FLASHRUSH_LOCAL_URL` or `http://127.0.0.1:8000`; non-loopback
targets are rejected.

## Automated tests

```bash
pytest tests/integration/test_local_harness.py -v
pytest tests/unit/test_locustfile.py -v   # skipped when Locust is not installed
```

The harness tests cover startup/health/graceful shutdown, HTTP routing and
validation, seed refusal, full lifecycle from `POST` through outbox publishing,
SQS processing, status transition, and notify delivery, asynchronous `202`
behavior, duplicate replay and idempotency conflicts, concurrent purchase
no-oversell invariants, corrupted-inventory/double-reservation detection,
unfinished queued-order detection, expected order counts, custom table names,
SQS retry/DLQ redrive, bounded Moto table/stream retention across repeated
transactions, priority backend-lock ordering/reentrancy, bounded concurrent
HTTP handler execution, loopback fault injection (`drop_order_response_after_commit`
commits once, drops the HTTP response, same-key retry recovers one logical
order/reservation, duplicate replays and disarmed/normal calls are unaffected,
and control endpoint validation), and the seed/verify CLIs. Locust tests cover
profiles and configuration validation, scenario A/B/C/D and alias behavior,
same-key/payload retry on timeout, 503, and reconnect failures, exhausted
retries remaining unrecovered failures, scenario D duplicate response and
same-`order_id` validation, preserved initial client failures, exponential
backoff with jitter, `submit-only` skipping polling, fault-injection arming and
post-run exercise enforcement, response validation, poll timeouts, unexpected
`404`/`5xx` reporting,
coordinator stall handling, verification drain behavior, and summary/exit-code
handling. The CI `test` job installs `requirements-loadtest.txt` and sets
`FLASHRUSH_REQUIRE_LOCUST=1`, so these Locust tests run and a missing Locust
dependency fails instead of skipping; CI also validates profile loading with
`python -m locust -f loadtests/locustfile.py --list` and runs Ruff over
`loadtests/`.

## Moto limitations and non-goals

- **No managed event source mappings**: Moto does not reproduce DynamoDB
  Streams polling/triggers or SQS event-source mapping delivery. The harness
  synthesizes stream events from committed writes and itself receives SQS
  messages before invoking the real handlers. This exercises real handler code
  and JSON event shapes, but not AWS's delivery/retry/ordering internals.
- **No realistic stream delivery semantics**: synthetic events are emitted
  only after successful commits (avoiding Moto's rolled-back stream records);
  duplicate delivery, shard ordering, and checkpoint behavior are not modeled
  as AWS does.
- **Moto transaction concurrency**: Moto's `transact_write_items` can lose
  updates under concurrent threads, so the harness serializes mocked backend
  operations with a shared lock. Real DynamoDB transaction isolation is not
  being measured.
- **No persistence or cross-process state**: Moto state lives in the harness
  process only. Restarting resets all tables, queues, topics, and subscriptions.
- **No AWS control-plane / security behavior**: no IAM enforcement, real
  Cognito token issuance/validation, API Gateway authorizer evaluation or
  throttling, SQS/DynamoDB service quotas, network or cold-start timing,
  CloudWatch alarms, or managed retry/backoff behavior. The harness only
  synthesizes API-Gateway-shaped JWT claims from the local-only
  `Bearer local:<subject>` header so the handlers' identity and ownership logic
  can be exercised.
- **Local fault injection only**: `/_local/faults` drops the HTTP response
  only after the real `place_order` handler commits in the local harness; it
  does not simulate a deployed API Gateway/Lambda failure and has no Terraform
  route. It is a controlled client-recovery exercise, not a test of AWS network
  fault behavior.
- **Not a production capacity benchmark**: do not present local results as AWS
  throughput. A deployed AWS load test with real infrastructure would be needed
  for that and was not performed.

## Recorded local runs (2026-12-28 to 2026-12-29)

> Historical note: these runs were recorded before Phase 8.1 added Cognito/JWT
> authentication to the Terraform topology and local auth emulation to the
> harness/Locust file. Their artifacts under `results/` are preserved as-is and
> were not re-recorded. Current harness routes require the local
> `Authorization: Bearer local:<subject>` header described above.

Environment: Windows 11 Home Single Language (10.0.26300) on a 13th Gen Intel
Core i5-13420H (8 cores / 12 logical processors), Python 3.12.10, Locust 2.48.0,
Moto 5.2.7, boto3 1.45.8. Each run started a fresh harness process with
`python scripts/local_api_server.py --port 8000 --log-level WARNING` (Moto state
is process-local and resets per run), seeded inventory via the real inventory
handler, executed one Locust run, and then ran
`scripts/verify_inventory.py --sale-id ... --sku SKU-1 --expected-order-count <N> --json`
against the still-running harness.

### Baseline scenarios (2026-12-28)

Each baseline run seeded stock 50 at unit price 19.99 via Locust. All five
Locust runs exited `0`, all independent verification CLI runs exited `0` with
`ok: true`, and every verification check passed.

HTTP results (30s default request timeout; 50 stock):

| Run | Users / attempts | Duration | HTTP requests (failed) | req/s | Avg / median / P95 latency (ms) |
|---|---:|---:|---:|---:|---:|
| Smoke, scenario A `unique` | 25 / 100 | 9.84 s | 491 (0) | 49.88 | 126.48 / 82.0 / 390.0 |
| Test 1, scenario A `unique` | 50 / 500 | 81.28 s | 5,064 (0) | 62.30 | 359.40 / 330.0 / 770.0 |
| Test 2, scenario A `unique` | 100 / 1,000 | 205.89 s | 10,600 (0) | 51.48 | 1,459.17 / 1,400.0 / 3,100.0 |
| Scenario B `duplicate`, smoke profile | 25 / 100 logical orders | 10.72 s | 585 (0) | 54.58 | 153.38 / 100.0 / 490.0 |
| Scenario C `status`, 5 users / 10 attempts, 2 s poll window | 5 / 10 | 4.52 s | 60 (0) | 13.29 | 33.15 / 14.0 / 100.0 |

Functional outcomes and invariants:

| Run | HTTP acceptance | Async processed / timeouts | DB-verified final outcomes | Peak server RSS |
|---|---|---|---|---:|
| Smoke | 100 orders created; 0 POST failures | 100/100; 0 poll timeouts | 100 total, 50 confirmed, 50 rejected out of stock, 0 queued; inventory available 0 + reserved 50 = 50 | 119.8 MB |
| Test 1 | 500 orders created; 0 POST failures | 500/500; 0 poll timeouts | 500 total, 50 confirmed, 450 rejected out of stock, 0 queued; 0 + 50 = 50 | 130.0 MB |
| Test 2 | 1,000 orders created; 0 POST failures | 1,000/1,000; 0 poll timeouts | 1,000 total, 50 confirmed, 950 rejected out of stock, 0 queued; 0 + 50 = 50 | 142.8 MB |
| Duplicate | 100 orders created; 100 duplicate replays verified with same order ID; 0 POST/replay failures | 100/100; 0 poll timeouts | 100 total, 50 confirmed, 50 rejected out of stock, 0 queued; 0 + 50 = 50 | 120.5 MB |
| Status | 10 orders created; 0 POST failures | 10/10; 0 poll timeouts | 10 total, 10 confirmed, 0 rejected, 0 queued; available 40 + reserved 10 = 50 | 110.9 MB |

Every baseline run reported zero status-poll failures, zero unexpected 404/5xx
responses, zero unexpected errors, zero unfinished/queued orders, zero
duplicate idempotency entries, and exact expected order counts. The Test 2
run's maximum observed HTTP response time was 7,903 ms; its P95 was 3,100 ms.
That tail latency is a local single-process Moto scheduling effect, not an AWS
number. An earlier Test 2 attempt with the previous 10 s request timeout
recorded two client-side GET timeouts (2 of 10,644 requests; the database still
verified all 1,000 orders terminal). That observed tail latency is why the
default `--request-timeout` was raised to 30 s; a request that exceeds 30 s
still fails the run.

Server pipeline counters confirmed all synthetic work drained: for Test 2,
4,000 stream events emitted and processed, 1,000 SQS messages received and
deleted (0 failed), 0 pending stream events, and no pipeline errors. Verification
read actual Moto table state and confirmed non-negative inventory,
`available + reserved == total_stock`, confirmed quantities matching reserved,
no double reservation, no duplicate idempotency orders, consistent idempotency
records, and all expected orders terminal. Aggregate artifacts (gitignored) are
in `results/final-batch-summary.json`, `results/final-*-summary.json`,
`results/final-*-stats.csv`, and `results/final-*-verify.json`.

### Extended profiles: Test 3 and Final (2026-12-28 to 2026-12-29)

Test 3 and Final were run locally against fresh loopback harnesses with stock
100 at unit price 19.99, scenario A `unique`, 200 users at spawn rate 25/s, and
the 30 s HTTP request timeout. Because Locust's built-in verification runs at
the end of Locust before the local async pipeline finishes draining, a local
one-off helper script (used only for those recorded runs, not shipped in the
repository) started a fresh harness, ran Locust with CSV/summary output, waited
until the pipeline was balanced and the DB reported zero queued orders, ran
`scripts/verify_inventory.py` as a separate process, sampled server RSS, and
requests graceful shutdown. No application or harness code was changed to make
these runs pass.

HTTP results (all requests include status polling; req/s is not purchase rate):

| Run | Users / attempts | Locust duration | HTTP requests (failed) | req/s | Avg / median / P95 latency (ms) | Peak server RSS | Post-Locust drain |
|---|---:|---:|---:|---:|---:|---:|---:|
| Test 3, canonical (`extended-test3-drain`) | 200 / 2,500 | 633.02 s | 14,357 (144) | 23.38 | 7,770.70 / 5,200 / 24,000 | 180.5 MB | 367.75 s |
| Final, canonical (`extended-final-rerun`) | 200 / 5,000 | 1,048.67 s | 16,062 (2,754) | 16.28 | 11,704.40 / 7,500 / 30,000 | 266.8 MB | 2,341.38 s |

Functional outcomes:

| Run | Client-observed acceptance and processing | Locust built-in summary (pre-drain) | Independent verification after drain (actual Moto DB) |
|---|---|---|---|
| Test 3 | 2,500/2,500 attempts claimed/completed; 2,458 POST 202 responses and 42 POST failures; client outcome 100 confirmed, 108 rejected out of stock, 102 status-poll failures, 2,148 poll timeouts; 0 invalid responses and 0 unexpected 404/5xx/errors | 2,500 total, 100 confirmed, 1,047 rejected, 1,353 queued; verification `ok: false` (unfinished orders and expected-count mismatch); Locust exit `1` | 2,500 total, 100 confirmed, 2,400 rejected out of stock, 0 queued, 0 rejected price-changed; available 0 + reserved 100 = total 100; 2,500 idempotency records, 0 duplicate keys/reservations, 11/11 checks true; verifier exit `0` |
| Final | 5,000/5,000 attempts claimed/completed; 2,554 POST 202 responses and 2,446 POST failures; client outcome 100 confirmed, 113 rejected out of stock, 308 status-poll failures, 2,033 poll timeouts; 0 invalid responses and 0 unexpected 404/5xx/errors | Built-in verification request failed with a 60 s read timeout, so DB outcome fields are null; Locust exit `1` | 5,000 total, 100 confirmed, 4,900 rejected out of stock, 0 queued, 0 rejected price-changed; available 0 + reserved 100 = total 100; 5,000 idempotency records, 0 duplicate keys/reservations, 11/11 checks true; verifier exit `0` |

In both extended runs Locust exited `1`, and the built-in checks
`inventory_verification_ok`, `no_http_failed_responses`, `no_poll_timeouts`,
`no_post_failures`, and `no_status_poll_failures` failed. Those are real
client-visible failures under 200-user load, not ignored results. In the Final
run all 5,000 orders were present in the database after drain even though the
client received only 2,554 valid POST `202` responses and 2,446 POST call
failures (recorded as expected HTTP 202, got 0); client failures remain
failures in the reported results. The post-drain verifier nevertheless confirmed
zero oversell, zero double reservations, zero duplicate idempotency orders, and
all orders terminal.

Server pipeline counters confirmed all synthetic work drained. Test 3 emitted
and processed 10,000/10,000 stream events and received/deleted 2,500/2,500 SQS
messages; Final emitted and processed 20,000/20,000 stream events and
received/deleted 5,000/5,000 SQS messages. Both ended with 0 failed messages,
0 pending stream events, and no pipeline errors. Both harnesses shut down
gracefully with exit code 0.

Canonical artifacts (gitignored) are
`results/extended-test3-drain-{run,summary,verify,stats}.json` plus its Locust
log, CSV, and server logs, and the equivalent `extended-final-rerun-*` files.
Two non-canonical intermediate attempts are also preserved under
`results/extended-test3-*` (initial 120 s drain cutoff, ending with 552 queued
orders and failed verification) and `results/extended-final-*` (interrupted
before post-run drain/verification).

Again: these are local Moto-harness figures only, not AWS throughput. They
include status-polling HTTP requests, use a fixed small stock so most orders
are rejected out of stock by design, and reflect the serialized single-process
Moto harness described above. No AWS deployment or benchmark was performed.
Test 3 and Final did not pass Locust's client-side checks; their DB correctness
was verified separately only after extended async drain.
