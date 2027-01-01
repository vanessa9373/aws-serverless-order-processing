"""Locust scenarios for the local FlashRush harness.

Runs only against the loopback-only ``scripts/local_api_server.py`` harness
(real Lambda handlers + in-process Moto). Non-loopback hosts are rejected.
Results measure this local Moto emulation on this machine, never deployed
AWS Lambda/SQS/DynamoDB throughput.

Scenarios (select exactly one with ``--scenario`` or a Locust user class):

* ``unique`` / ``UniquePurchaseUser`` (A): unique customer and idempotency
  key per attempt, quantity 1, POST order, track order_id, poll status until
  a terminal state (or skip polling when ``--poll-strategy none``).

All scenarios authenticate against the local harness with a synthetic
per-customer ``Authorization: Bearer local:<subject>`` token (the harness
emulates API Gateway JWT authorizer claims from this local-only header).
Order bodies never include ``customer_id``; the same subject is used for the
POST and every status poll or idempotent replay for that order.
* ``duplicate`` / ``DuplicatePurchaseUser`` (B): POST a new order, replay the
  identical payload and Idempotency-Key, require HTTP 200 with
  ``duplicate=true`` and the same order_id, then poll that order to terminal.
* ``status`` / ``OrderStatusPollUser`` (C): create setup orders through the
  real order endpoint, then poll ``GET /orders/{order_id}`` for a bounded
  duration; valid statuses succeed and unexpected 404/5xx are reported.
* ``recovery`` / ``AmbiguousTimeoutRecoveryUser`` (D): send one payload and
  Idempotency-Key; when the POST times out/disconnects or returns an
  ambiguous 503, retry the exact same payload/key (never a new key) and
  accept HTTP 200 ``duplicate=true`` as duplicate recovery, then poll the
  recovered order to terminal. Initial timeout counts, successful duplicate
  recoveries, and unrecovered failures are reported separately.

Profiles (``--load-profile``): smoke (25 users / 100 attempts), test1 (50 /
500), test2 (100 / 1000), test3 (200 / 2500), final (200 / 5000), plus
focused profiles ``submit-only`` (200/2500, no status polling), ``submit-poll``
(50/500, exponential polling backoff), ``duplicate-recovery`` (25/100,
scenario D), and ``status-only`` (100/1000, scenario C). Override user count,
spawn rate and attempts with Locust's ``-u`` / ``-r`` and ``--attempts``. The
default is smoke; nothing defaults to thousands of concurrent users.
"""
from __future__ import annotations

import json
import logging
import random
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import gevent
import requests
from locust import HttpUser, constant, events, task
from locust.exception import StopUser

DEFAULT_HOST = "http://127.0.0.1:8000"
LOCAL_WARNING = (
    "Measured against the local loopback Moto harness; these numbers are not "
    "deployed AWS throughput."
)
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
VALID_ORDER_STATUSES = frozenset(
    {
        "queued",
        "confirmed",
        "rejected_out_of_stock",
        "rejected_price_changed",
    }
)
TERMINAL_ORDER_STATUSES = frozenset(
    {"confirmed", "rejected_out_of_stock", "rejected_price_changed"}
)
SCENARIO_CLASSES = {
    "unique": "UniquePurchaseUser",
    "duplicate": "DuplicatePurchaseUser",
    "status": "OrderStatusPollUser",
    "recovery": "AmbiguousTimeoutRecoveryUser",
}
CLASS_SCENARIOS = {class_name: scenario for scenario, class_name in SCENARIO_CLASSES.items()}
SCENARIO_ALIASES = {
    "a": "unique",
    "unique": "unique",
    "b": "duplicate",
    "duplicate": "duplicate",
    "c": "status",
    "status": "status",
    "d": "recovery",
    "recovery": "recovery",
    "ambiguous": "recovery",
    "ambiguous-timeout": "recovery",
    "duplicate-recovery": "recovery",
    "duplicate_recovery": "recovery",
}
POLL_STRATEGIES = ("fixed", "backoff", "none")
POLL_BACKOFF_SECONDS = (0.5, 1.0, 2.0, 4.0)
POLL_BACKOFF_JITTER = 0.2
FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT = "drop_order_response_after_commit"
FAULT_INJECTION_CHOICES = ("none", FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT)

FAILURE_COUNTERS = (
    "post_failures",
    "duplicate_replay_failures",
    "status_poll_failures",
    "poll_timeouts",
    "invalid_responses",
    "unexpected_404_responses",
    "unexpected_5xx_responses",
    "unexpected_errors",
    "initial_timeout_failures",
    "initial_transport_disconnects",
    "initial_ambiguous_503_responses",
    "retry_transport_failures",
    "retry_ambiguous_503_responses",
    "unrecovered_failures",
    "recovery_failures",
)
EVENT_COUNTERS = (
    "orders_created",
    "duplicate_replays_verified",
    "status_sessions_terminal",
    "successful_duplicate_recoveries",
    "recovered_orders",
    "ambiguous_http_requests",
    "recovery_retry_requests",
    "recovered_ambiguous_http_failures",
)

logger = logging.getLogger("flashrush.loadtest")


@dataclass(frozen=True)
class Profile:
    name: str
    users: int
    spawn_rate: float
    attempts: int
    scenario: str | None = None
    poll_strategy: str | None = None
    fault_injection: str | None = None


PROFILES = {
    "smoke": Profile("smoke", users=25, spawn_rate=10.0, attempts=100),
    "test1": Profile("test1", users=50, spawn_rate=10.0, attempts=500),
    "test2": Profile("test2", users=100, spawn_rate=20.0, attempts=1000),
    "test3": Profile("test3", users=200, spawn_rate=25.0, attempts=2500),
    "final": Profile("final", users=200, spawn_rate=25.0, attempts=5000),
    "submit-only": Profile(
        "submit-only",
        users=200,
        spawn_rate=25.0,
        attempts=2500,
        scenario="unique",
        poll_strategy="none",
    ),
    "submit-poll": Profile(
        "submit-poll",
        users=50,
        spawn_rate=10.0,
        attempts=500,
        scenario="unique",
        poll_strategy="backoff",
    ),
    "duplicate-recovery": Profile(
        "duplicate-recovery",
        users=25,
        spawn_rate=5.0,
        attempts=100,
        scenario="recovery",
        poll_strategy="backoff",
        fault_injection=FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT,
    ),
    "status-only": Profile(
        "status-only",
        users=100,
        spawn_rate=20.0,
        attempts=1000,
        scenario="status",
    ),
}


@dataclass(frozen=True)
class RunConfig:
    base_url: str
    profile: str
    scenario: str
    run_id: str
    sale_id: str
    sku: str
    inventory: int
    unit_price: str
    attempts: int
    users: int
    spawn_rate: float
    poll_timeout: float
    poll_interval: float
    status_poll_duration: float
    request_timeout: float
    summary_json: str | None
    verify_wait: float = 15.0
    poll_strategy: str = "fixed"
    recovery_retries: int = 5
    recovery_retry_interval: float = 0.5
    fault_injection: str | None = None


@dataclass
class PostResult:
    accepted: bool
    status_code: int
    body: dict | None
    error_kind: str | None
    error: str | None


@dataclass
class StatusResult:
    ok: bool
    status_code: int
    order_status: str | None
    error_kind: str | None
    error: str | None


def _abort(message: str) -> None:
    logger.error("FlashRush load-test configuration error: %s", message)
    raise SystemExit(2)


def _make_run_id() -> str:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(4)}"


def _normalize_scenario(value: str | None) -> str:
    if value is None:
        return "unique"
    normalized = SCENARIO_ALIASES.get(value.strip().lower())
    if normalized is None:
        raise ValueError(f"unknown scenario {value!r}")
    return normalized


def _is_ambiguous_post_result(result: PostResult) -> bool:
    if result.accepted:
        return False
    if result.error_kind in ("transport_timeout", "transport_error"):
        return True
    return result.error_kind == "http_error" and result.status_code == 503


def _response_order_id(result: PostResult) -> str | None:
    if not isinstance(result.body, dict):
        return None
    order_id = result.body.get("order_id")
    if isinstance(order_id, str) and order_id.strip():
        return order_id.strip()
    return None


def _validate_base_url(value: str) -> str:
    candidate = value.strip()
    try:
        parsed = urlsplit(candidate)
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid local harness base URL: {value!r}") from exc
    if parsed.scheme != "http":
        raise ValueError(
            f"host must use plain http for the local loopback harness: {value!r}"
        )
    if parsed.hostname not in LOOPBACK_HOSTS:
        raise ValueError(
            "host must be the local loopback harness "
            "(http://127.0.0.1 or http://localhost); refusing non-loopback target"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("host must not include credentials")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError("host must be a base URL without a path, query, or fragment")
    return candidate.rstrip("/")


def _normalize_unit_price(value: str) -> str:
    try:
        price = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError) as exc:
        raise ValueError(f"unit price is not a valid decimal: {value!r}") from exc
    if not price.is_finite() or price <= 0:
        raise ValueError("unit price must be a positive finite number")
    rounded = price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if rounded <= 0:
        raise ValueError("unit price must be at least 0.01")
    return format(rounded, "f")


def _require_positive_float(name: str, value: float) -> float:
    number = float(value)
    if not (number > 0):
        raise ValueError(f"{name} must be > 0")
    return number


def _require_non_negative_float(name: str, value: float) -> float:
    number = float(value)
    if not (number >= 0):
        raise ValueError(f"{name} must be >= 0")
    return number


class LoadTestState:
    """Shared coordinator state for one Locust run (gevent greenlets)."""

    def __init__(self, config: RunConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        self.attempts_claimed = 0
        self.attempts_completed = 0
        self.attempts_in_flight = 0
        self.outcomes: Counter[str] = Counter()
        self.counters: Counter[str] = Counter()
        self.expected_order_ids: dict[str, None] = {}
        self.started_monotonic: float | None = None
        self.finished_monotonic: float | None = None
        self.started_at: str | None = None
        self.seed_response: dict | None = None
        self.fault_injection_response: dict | None = None
        self.summary: dict | None = None
        self.finalized = False
        self.coordinator_stalled = False
        self.coordinator_greenlet: Any = None

    def claim_attempt(self) -> int | None:
        with self._lock:
            if self.attempts_claimed >= self.config.attempts:
                return None
            self.attempts_claimed += 1
            self.attempts_in_flight += 1
            return self.attempts_claimed

    def finish_attempt(self, outcome: str) -> None:
        with self._lock:
            self.attempts_completed += 1
            self.attempts_in_flight = max(self.attempts_in_flight - 1, 0)
            self.outcomes[outcome] += 1

    def increment(self, name: str, delta: int = 1) -> None:
        with self._lock:
            self.counters[name] += delta

    def record_order_id(self, order_id: object) -> None:
        if isinstance(order_id, str) and order_id.strip():
            with self._lock:
                self.expected_order_ids.setdefault(order_id.strip(), None)

    def mark_started(self) -> None:
        with self._lock:
            if self.started_monotonic is None:
                self.started_monotonic = time.monotonic()
                self.started_at = datetime.now(UTC).isoformat()

    def mark_finished(self) -> None:
        with self._lock:
            if self.finished_monotonic is None:
                self.finished_monotonic = time.monotonic()

    def mark_coordinator_stalled(self) -> None:
        with self._lock:
            self.coordinator_stalled = True

    def progress_marker(self) -> tuple[int, int, int]:
        with self._lock:
            return (
                self.attempts_claimed,
                self.attempts_completed,
                self.attempts_in_flight,
            )

    def attempts_drained(self) -> bool:
        with self._lock:
            return (
                self.attempts_claimed >= self.config.attempts
                and self.attempts_in_flight == 0
            )

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "attempts_claimed": self.attempts_claimed,
                "attempts_completed": self.attempts_completed,
                "attempts_in_flight": self.attempts_in_flight,
                "outcomes": dict(self.outcomes),
                "counters": dict(self.counters),
                "expected_order_ids": list(self.expected_order_ids),
                "started_monotonic": self.started_monotonic,
                "finished_monotonic": self.finished_monotonic,
                "started_at": self.started_at,
                "coordinator_stalled": self.coordinator_stalled,
            }


def _safe_json_object(response: Any) -> tuple[dict | None, str | None]:
    try:
        parsed = response.json()
    except Exception as exc:  # requests raises several JSON decode types
        return None, f"response body is not valid JSON ({type(exc).__name__})"
    if not isinstance(parsed, dict):
        return None, "response body is not a JSON object"
    return parsed, None


def _local_auth_headers(subject: str) -> dict[str, str]:
    """Build the local harness's synthetic verified-JWT bearer header."""
    return {"Authorization": f"Bearer local:{subject}"}


def _post_order(
    user: HttpUser,
    state: LoadTestState,
    payload: dict,
    idempotency_key: str,
    *,
    subject: str,
    expect_status: int,
    expect_duplicate: bool,
    expected_order_id: str | None = None,
) -> PostResult:
    config = state.config
    url = f"/sales/{quote(config.sale_id, safe='')}/orders"
    headers = {
        "Idempotency-Key": idempotency_key,
        "Accept": "application/json",
        **_local_auth_headers(subject),
    }
    name = "POST /sales/{sale_id}/orders"
    with user.client.post(
        url,
        json=payload,
        headers=headers,
        name=name,
        catch_response=True,
        timeout=config.request_timeout,
    ) as response:
        status_code = int(getattr(response, "status_code", 0) or 0)
        transport_error = getattr(response, "error", None)
        if transport_error is not None or status_code == 0:
            transport_name = type(transport_error).__name__ if transport_error else ""
            message_text = str(transport_error or "")
            if (
                isinstance(transport_error, requests.exceptions.Timeout)
                or "timeout" in transport_name.lower()
                or "timeout" in message_text.lower()
            ):
                error_kind = "transport_timeout"
            else:
                error_kind = "transport_error"
            error = (
                f"{error_kind}: {transport_name}: {message_text}"
                if transport_name
                else f"{error_kind}: no HTTP response"
            )
            if isinstance(transport_error, Exception):
                response.failure(transport_error)
            else:
                response.failure(error)
            return PostResult(False, status_code, None, error_kind, error)

        body, parse_error = _safe_json_object(response)
        error: str | None = None
        error_kind: str | None = None

        if status_code != expect_status:
            detail = ""
            if isinstance(body, dict) and body.get("error"):
                detail = f" ({body.get('error')})"
            error = f"expected HTTP {expect_status}, got {status_code}{detail}"
            error_kind = "http_error"
        elif parse_error is not None:
            error = parse_error
            error_kind = "invalid_response"
        else:
            assert body is not None
            order_id = body.get("order_id")
            order_status = body.get("status")
            duplicate_flag = body.get("duplicate")
            if not isinstance(order_id, str) or not order_id.strip():
                error = "response is missing a valid order_id"
                error_kind = "invalid_response"
            elif order_status not in VALID_ORDER_STATUSES:
                error = f"response has invalid order status {order_status!r}"
                error_kind = "invalid_response"
            elif expect_duplicate:
                if duplicate_flag is not True:
                    error = f"duplicate replay returned duplicate={duplicate_flag!r}"
                    error_kind = "invalid_response"
                elif expected_order_id is not None and order_id != expected_order_id:
                    error = (
                        "duplicate replay returned a different order_id "
                        f"({order_id!r} != {expected_order_id!r})"
                    )
                    error_kind = "duplicate_mismatch"
            else:
                if duplicate_flag is not False:
                    error = f"new order returned duplicate={duplicate_flag!r}"
                    error_kind = "invalid_response"
                elif order_status != "queued":
                    error = f"new order returned status {order_status!r}, expected 'queued'"
                    error_kind = "invalid_response"

        if error is not None:
            response.failure(error)
            return PostResult(False, status_code, body, error_kind, error)

        response.success()
        return PostResult(True, status_code, body, None, None)


def _fetch_order_status(
    user: HttpUser,
    state: LoadTestState,
    order_id: str,
    subject: str,
) -> StatusResult:
    url = f"/orders/{quote(order_id, safe='')}"
    with user.client.get(
        url,
        name="GET /orders/{order_id}",
        catch_response=True,
        timeout=state.config.request_timeout,
        headers={"Accept": "application/json", **_local_auth_headers(subject)},
    ) as response:
        status_code = int(getattr(response, "status_code", 0) or 0)
        body, parse_error = _safe_json_object(response)
        error: str | None = None
        error_kind: str | None = None
        order_status: str | None = None

        if status_code != 200:
            error = f"expected HTTP 200, got {status_code}"
            error_kind = "http_error"
        elif parse_error is not None:
            error = parse_error
            error_kind = "invalid_response"
        else:
            assert body is not None
            response_order_id = body.get("order_id")
            raw_status = body.get("status")
            if not isinstance(response_order_id, str) or response_order_id != order_id:
                error = (
                    f"order status response order_id mismatch: "
                    f"{response_order_id!r} != {order_id!r}"
                )
                error_kind = "invalid_response"
            elif not isinstance(raw_status, str) or raw_status not in VALID_ORDER_STATUSES:
                error = f"invalid order status {raw_status!r}"
                error_kind = "invalid_response"
            else:
                order_status = raw_status

        if error is not None:
            response.failure(error)
            return StatusResult(False, status_code, None, error_kind, error)

        response.success()
        return StatusResult(True, 200, order_status, None, None)


def _record_http_status_failure(state: LoadTestState, status_code: int) -> None:
    if status_code == 404:
        state.increment("unexpected_404_responses")
    elif 500 <= status_code <= 599:
        state.increment("unexpected_5xx_responses")


def _record_post_failure(state: LoadTestState, result: PostResult, counter: str) -> None:
    state.increment(counter)
    _record_http_status_failure(state, result.status_code)
    if result.error_kind == "invalid_response":
        state.increment("invalid_responses")


def _record_status_failure(state: LoadTestState, result: StatusResult) -> None:
    state.increment("status_poll_failures")
    _record_http_status_failure(state, result.status_code)
    if result.error_kind == "invalid_response":
        state.increment("invalid_responses")


def _new_order_payload(config: RunConfig, attempt: int) -> tuple[dict, str, str]:
    token = secrets.token_hex(6)
    subject = f"{config.run_id}-customer-{attempt}-{token}"
    idempotency_key = f"{config.run_id}-idempotency-{attempt}-{token}"
    payload = {
        "items": [{"sku": config.sku, "quantity": 1}],
    }
    return payload, idempotency_key, subject


def _poll_delay(config: RunConfig, poll_index: int) -> float:
    if config.poll_strategy == "fixed":
        return config.poll_interval
    if config.poll_strategy == "backoff":
        base = POLL_BACKOFF_SECONDS[min(poll_index, len(POLL_BACKOFF_SECONDS) - 1)]
        return base * random.uniform(
            1.0 - POLL_BACKOFF_JITTER, 1.0 + POLL_BACKOFF_JITTER
        )
    return 0.0


def _poll_until_terminal(
    user: HttpUser, state: LoadTestState, order_id: str, subject: str
) -> str:
    config = state.config
    deadline = time.monotonic() + config.poll_timeout
    poll_index = 0
    while True:
        result = _fetch_order_status(user, state, order_id, subject)
        if not result.ok:
            _record_status_failure(state, result)
            return "poll_failed"
        assert result.order_status is not None
        if result.order_status in TERMINAL_ORDER_STATUSES:
            return result.order_status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            state.increment("poll_timeouts")
            return "poll_timeout"
        delay = _poll_delay(config, poll_index)
        poll_index += 1
        gevent.sleep(min(delay, remaining))


def _execute_unique_purchase(user: HttpUser, state: LoadTestState, attempt: int) -> str:
    payload, idempotency_key, subject = _new_order_payload(state.config, attempt)
    result = _post_order(
        user,
        state,
        payload,
        idempotency_key,
        subject=subject,
        expect_status=202,
        expect_duplicate=False,
    )
    if not result.accepted:
        _record_post_failure(state, result, "post_failures")
        return "post_failed"
    assert result.body is not None
    order_id = result.body["order_id"]
    state.increment("orders_created")
    state.record_order_id(order_id)
    if state.config.poll_strategy == "none":
        return "submitted"
    return _poll_until_terminal(user, state, order_id, subject)


def _execute_duplicate_purchase(user: HttpUser, state: LoadTestState, attempt: int) -> str:
    payload, idempotency_key, subject = _new_order_payload(state.config, attempt)
    first = _post_order(
        user,
        state,
        payload,
        idempotency_key,
        subject=subject,
        expect_status=202,
        expect_duplicate=False,
    )
    if not first.accepted:
        _record_post_failure(state, first, "post_failures")
        return "post_failed"
    assert first.body is not None
    order_id = first.body["order_id"]
    state.increment("orders_created")
    state.record_order_id(order_id)

    replay = _post_order(
        user,
        state,
        payload,
        idempotency_key,
        subject=subject,
        expect_status=200,
        expect_duplicate=True,
        expected_order_id=order_id,
    )
    if isinstance(replay.body, dict):
        state.record_order_id(replay.body.get("order_id"))
    if replay.accepted:
        state.increment("duplicate_replays_verified")
    else:
        _record_post_failure(state, replay, "duplicate_replay_failures")

    return _poll_until_terminal(user, state, order_id, subject)


def _record_ambiguous_post(
    state: LoadTestState, result: PostResult, *, initial: bool
) -> None:
    state.increment("ambiguous_http_requests")
    if result.status_code == 503:
        if initial:
            state.increment("initial_ambiguous_503_responses")
        else:
            state.increment("retry_ambiguous_503_responses")
        return
    if initial:
        if result.error_kind == "transport_timeout":
            state.increment("initial_timeout_failures")
        else:
            state.increment("initial_transport_disconnects")
    else:
        state.increment("retry_transport_failures")


def _record_unrecovered_recovery(state: LoadTestState, result: PostResult) -> None:
    state.increment("unrecovered_failures")
    state.increment("recovery_failures")
    state.increment("post_failures")
    # Ambiguous 503s are tracked in the dedicated recovery counters; keep them
    # out of unexpected_5xx_responses. Non-ambiguous retry failures (for
    # example an unexpected 500 or invalid payload) are reported as usual.
    if not _is_ambiguous_post_result(result):
        _record_http_status_failure(state, result.status_code)
    if result.error_kind == "invalid_response":
        state.increment("invalid_responses")


def _execute_ambiguous_recovery(
    user: HttpUser, state: LoadTestState, attempt: int
) -> str:
    config = state.config
    payload, idempotency_key, subject = _new_order_payload(config, attempt)
    initial = _post_order(
        user,
        state,
        payload,
        idempotency_key,
        subject=subject,
        expect_status=202,
        expect_duplicate=False,
    )
    if initial.accepted:
        assert initial.body is not None
        order_id = initial.body["order_id"]
        state.increment("orders_created")
        state.record_order_id(order_id)
        return _poll_until_terminal(user, state, order_id, subject)
    if not _is_ambiguous_post_result(initial):
        _record_post_failure(state, initial, "post_failures")
        return "post_failed"

    _record_ambiguous_post(state, initial, initial=True)
    ambiguous_responses = 1
    expected_order_id = _response_order_id(initial)
    last_result = initial
    for _ in range(config.recovery_retries):
        if config.recovery_retry_interval > 0:
            gevent.sleep(config.recovery_retry_interval)
        state.increment("recovery_retry_requests")
        retry = _post_order(
            user,
            state,
            payload,
            idempotency_key,
            subject=subject,
            expect_status=200,
            expect_duplicate=True,
            expected_order_id=expected_order_id,
        )
        if retry.accepted:
            assert retry.body is not None
            order_id = retry.body["order_id"]
            state.increment("successful_duplicate_recoveries")
            state.increment("recovered_orders")
            state.increment(
                "recovered_ambiguous_http_failures", ambiguous_responses
            )
            state.record_order_id(order_id)
            return _poll_until_terminal(user, state, order_id, subject)
        if _is_ambiguous_post_result(retry):
            _record_ambiguous_post(state, retry, initial=False)
            ambiguous_responses += 1
            last_result = retry
            if expected_order_id is None:
                expected_order_id = _response_order_id(retry)
            continue
        _record_unrecovered_recovery(state, retry)
        return "unrecovered_failure"
    _record_unrecovered_recovery(state, last_result)
    return "unrecovered_failure"


def _execute_status_polling(user: HttpUser, state: LoadTestState, attempt: int) -> str:
    payload, idempotency_key, subject = _new_order_payload(state.config, attempt)
    created = _post_order(
        user,
        state,
        payload,
        idempotency_key,
        subject=subject,
        expect_status=202,
        expect_duplicate=False,
    )
    if not created.accepted:
        _record_post_failure(state, created, "post_failures")
        return "post_failed"
    assert created.body is not None
    order_id = created.body["order_id"]
    state.increment("orders_created")
    state.record_order_id(order_id)

    deadline = time.monotonic() + state.config.status_poll_duration
    observed_terminal: str | None = None
    poll_index = 0
    while True:
        result = _fetch_order_status(user, state, order_id, subject)
        if not result.ok:
            _record_status_failure(state, result)
            return "poll_failed"
        assert result.order_status is not None
        if result.order_status in TERMINAL_ORDER_STATUSES:
            observed_terminal = result.order_status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if state.config.poll_strategy == "none":
            delay = state.config.poll_interval
        else:
            delay = _poll_delay(state.config, poll_index)
            poll_index += 1
        gevent.sleep(min(delay, remaining))

    if observed_terminal is not None:
        state.increment("status_sessions_terminal")
        return observed_terminal
    state.increment("poll_timeouts")
    return "poll_timeout"


class _FlashRushScenario(HttpUser):
    """Common attempt loop: claim from the shared coordinator, then execute."""

    abstract = True
    host = DEFAULT_HOST
    wait_time = constant(0)

    def _get_state(self) -> LoadTestState:
        state = getattr(self.environment, "flashrush_state", None)
        if not isinstance(state, LoadTestState):
            raise StopUser()
        return state

    def _run_attempts(
        self,
        execute: Callable[[HttpUser, LoadTestState, int], str],
    ) -> None:
        state = self._get_state()
        while True:
            attempt = state.claim_attempt()
            if attempt is None:
                raise StopUser()
            outcome = "unexpected_error"
            try:
                outcome = execute(self, state, attempt)
            except Exception:
                logger.exception(
                    "Unexpected error in %s attempt %s", state.config.scenario, attempt
                )
                state.increment("unexpected_errors")
                outcome = "unexpected_error"
            finally:
                state.finish_attempt(outcome or "unexpected_error")


class UniquePurchaseUser(_FlashRushScenario):
    """Scenario A: unique purchases, poll each order until terminal."""

    abstract = False

    @task
    def unique_purchase(self) -> None:
        self._run_attempts(_execute_unique_purchase)


class DuplicatePurchaseUser(_FlashRushScenario):
    """Scenario B: replay the same payload/key and verify one order."""

    abstract = False

    @task
    def duplicate_purchase(self) -> None:
        self._run_attempts(_execute_duplicate_purchase)


class OrderStatusPollUser(_FlashRushScenario):
    """Scenario C: bounded order status polling with status checks."""

    abstract = False

    @task
    def poll_order_status(self) -> None:
        self._run_attempts(_execute_status_polling)


class AmbiguousTimeoutRecoveryUser(_FlashRushScenario):
    """Scenario D: recover ambiguous POST outcomes with the same key/payload."""

    abstract = False

    @task
    def ambiguous_timeout_recovery(self) -> None:
        self._run_attempts(_execute_ambiguous_recovery)


@events.init_command_line_parser.add_listener
def _register_custom_arguments(parser, **kwargs) -> None:
    group = parser.add_argument_group("FlashRush local load test")
    group.add_argument(
        "--load-profile",
        choices=tuple(PROFILES),
        default="smoke",
        help=(
            "load profile: smoke=25/100, test1=50/500, test2=100/1000, "
            "test3=200/2500, final=200/5000, submit-only=200/2500 (no polling), "
            "submit-poll=50/500 (backoff polling), duplicate-recovery=25/100 "
            "(scenario D), status-only=100/1000 (scenario C); default: smoke"
        ),
    )
    group.add_argument(
        "--scenario",
        choices=(
            "unique",
            "duplicate",
            "status",
            "recovery",
            "a",
            "b",
            "c",
            "d",
            "ambiguous",
            "ambiguous-timeout",
            "duplicate-recovery",
            "duplicate_recovery",
        ),
        default=None,
        help=(
            "scenario A/unique, B/duplicate, C/status, or D/recovery "
            "(or pass a Locust User class name); default: profile default, "
            "otherwise unique"
        ),
    )
    group.add_argument(
        "--poll-strategy",
        choices=POLL_STRATEGIES,
        default=None,
        help=(
            "terminal status polling strategy: fixed, backoff "
            "(~0.5s->1s->2s->4s with jitter), or none (unique scenario only); "
            "default: profile value, otherwise fixed"
        ),
    )
    group.add_argument(
        "--recovery-retries",
        type=int,
        default=5,
        help="scenario D same-key retry attempts after an ambiguous POST (default: 5)",
    )
    group.add_argument(
        "--recovery-retry-interval",
        type=float,
        default=0.5,
        help="seconds between scenario D same-key retries (default: 0.5)",
    )
    group.add_argument(
        "--fault-injection",
        choices=FAULT_INJECTION_CHOICES,
        default=None,
        help=(
            "local harness fault injection mode (scenario D only); default: "
            "profile value (duplicate-recovery arms drop_order_response_after_commit)"
        ),
    )
    group.add_argument(
        "--run-id",
        default=None,
        help="run identifier; default: UTC timestamp + random suffix",
    )
    group.add_argument(
        "--sale-id",
        default=None,
        help="sale identifier; default: sale-<run-id>",
    )
    group.add_argument("--sku", default="SKU-1", help="SKU (default: SKU-1)")
    group.add_argument(
        "--inventory",
        type=int,
        default=50,
        help="initial stock seeded for --sku (default: 50)",
    )
    group.add_argument(
        "--unit-price",
        default="19.99",
        help="authoritative unit price seeded for --sku (default: 19.99)",
    )
    group.add_argument(
        "--attempts",
        type=int,
        default=None,
        help="total purchase attempts; default: profile value",
    )
    group.add_argument(
        "--poll-timeout",
        type=float,
        default=30.0,
        help="seconds to wait for a terminal order status (default: 30)",
    )
    group.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help=(
            "seconds between status polls (default: 0.5; the local Moto harness "
            "serializes mocked AWS operations, so aggressive polling starves the pipeline)"
        ),
    )
    group.add_argument(
        "--status-poll-duration",
        type=float,
        default=1.0,
        help="bounded polling duration per status-scenario order in seconds (default: 1.0)",
    )
    group.add_argument(
        "--request-timeout",
        type=float,
        default=30.0,
        help=(
            "HTTP request timeout in seconds (default: 30; local single-process "
            "Moto can have multi-second tail latency at high user counts)"
        ),
    )
    group.add_argument(
        "--verify-wait",
        type=float,
        default=15.0,
        help=(
            "seconds to wait after attempts for unfinished orders to reach a "
            "terminal state before final verification (default: 15; 0 disables)"
        ),
    )
    group.add_argument(
        "--summary-json",
        default=None,
        help="optional path to write the local run summary JSON",
    )


def _resolve_selection(options, *, default_scenario: str = "unique") -> str:
    requested = list(getattr(options, "user_classes", []) or [])
    requested_unique = list(dict.fromkeys(requested))
    scenario_option = getattr(options, "scenario", None)
    normalized_option = _normalize_scenario(scenario_option) if scenario_option else None

    if len(requested_unique) > 1:
        _abort(
            "select exactly one Locust scenario/user class; got "
            + ", ".join(requested_unique)
        )
    if requested_unique:
        class_name = requested_unique[0]
        class_scenario = CLASS_SCENARIOS.get(class_name)
        if class_scenario is None:
            _abort(
                f"unknown scenario user class {class_name!r}; expected one of "
                + ", ".join(SCENARIO_CLASSES.values())
            )
        if normalized_option is not None and normalized_option != class_scenario:
            _abort(
                f"--scenario {normalized_option!r} conflicts with user class {class_name!r}"
            )
        return class_scenario
    return normalized_option or _normalize_scenario(default_scenario)


def _seed_inventory(config: RunConfig) -> dict:
    url = f"{config.base_url}/_local/inventory"
    payload = {
        "sale_id": config.sale_id,
        "items": [
            {
                "sku": config.sku,
                "stock": config.inventory,
                "unit_price": config.unit_price,
            }
        ],
    }
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(url, json=payload, timeout=15.0)
    except requests.RequestException as exc:
        _abort(
            f"could not reach the local harness at {config.base_url} to seed inventory: "
            f"{exc}. Start it with: python scripts/local_api_server.py"
        )
    finally:
        session.close()

    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:500]}
    if response.status_code != 201:
        if response.status_code == 409:
            _abort(
                f"inventory already exists for sale {config.sale_id!r}; refusing to reset it. "
                "Use a new run-id/sale-id or seed a fresh sale."
            )
        _abort(
            f"inventory seeding failed with HTTP {response.status_code}: {body}"
        )
    if not isinstance(body, dict):
        return {"status_code": response.status_code}
    return body


def _arm_fault_injection(config: RunConfig) -> dict:
    if config.fault_injection is None:
        return {}
    url = f"{config.base_url}/_local/faults"
    payload = {"mode": config.fault_injection, "count": config.attempts}
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(url, json=payload, timeout=15.0)
    except requests.RequestException as exc:
        _abort(
            f"could not arm local harness fault injection at {config.base_url}: {exc}"
        )
    finally:
        session.close()

    try:
        body = response.json()
    except ValueError:
        body = {"raw": response.text[:500]}
    if response.status_code != 200 or not isinstance(body, dict):
        _abort(
            f"fault injection arming failed with HTTP {response.status_code}: {body}"
        )
    if body.get("mode") != config.fault_injection:
        _abort(f"fault injection arming returned unexpected mode: {body}")
    if (
        config.fault_injection == FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT
        and body.get("drop_order_responses_remaining") != config.attempts
    ):
        _abort(
            "fault injection arming did not reserve the requested attempt count: "
            f"{body}"
        )
    return body


def _fetch_fault_status(config: RunConfig) -> dict:
    url = f"{config.base_url}/_local/faults"
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.get(url, timeout=15.0)
        json_error = False
        try:
            body = response.json()
        except ValueError:
            json_error = True
            body = {"raw": response.text[:500]}
        return {
            "ok": (
                response.status_code == 200
                and isinstance(body, dict)
                and not json_error
            ),
            "http_status": int(response.status_code),
            "body": body,
        }
    except requests.RequestException as exc:
        return {"ok": False, "http_status": None, "error": str(exc)}
    finally:
        session.close()


def _build_config(options, environment) -> tuple[RunConfig, str]:
    profile_name = getattr(options, "load_profile", "smoke")
    profile = PROFILES.get(profile_name)
    if profile is None:
        _abort(f"unknown load profile {profile_name!r}")
    assert profile is not None

    try:
        scenario = _resolve_selection(
            options, default_scenario=profile.scenario or "unique"
        )
        base_url = _validate_base_url(getattr(options, "host", None) or DEFAULT_HOST)
    except ValueError as exc:
        _abort(str(exc))

    if getattr(options, "master", False) or getattr(options, "worker", False):
        _abort("the local FlashRush harness supports only a single-process Locust run")

    raw_poll_strategy = getattr(options, "poll_strategy", None)
    poll_strategy = raw_poll_strategy or profile.poll_strategy or "fixed"
    if poll_strategy not in POLL_STRATEGIES:
        _abort(f"unknown poll strategy {poll_strategy!r}")

    raw_fault_injection = getattr(options, "fault_injection", None)
    if raw_fault_injection is None:
        fault_injection = (
            profile.fault_injection if scenario == "recovery" else None
        )
    elif raw_fault_injection == "none":
        fault_injection = None
    else:
        fault_injection = raw_fault_injection
    if fault_injection is not None:
        if fault_injection not in FAULT_INJECTION_CHOICES[1:]:
            _abort(f"unknown fault injection mode {fault_injection!r}")
        if scenario != "recovery":
            _abort("--fault-injection is only supported with scenario recovery")

    users = getattr(options, "num_users", None)
    if users is None:
        users = profile.users
    spawn_rate = getattr(options, "spawn_rate", None)
    if spawn_rate is None:
        spawn_rate = profile.spawn_rate
    attempts = getattr(options, "attempts", None)
    if attempts is None:
        attempts = profile.attempts
    if isinstance(users, bool) or int(users) < 1:
        _abort("max concurrent users (-u/--users) must be a positive integer")
    users = int(users)
    if isinstance(attempts, bool) or int(attempts) < 1:
        _abort("--attempts must be a positive integer")
    attempts = int(attempts)
    try:
        spawn_rate = _require_positive_float("spawn rate", spawn_rate)
        poll_timeout = _require_positive_float("--poll-timeout", getattr(options, "poll_timeout", 30.0))
        poll_interval = _require_positive_float("--poll-interval", getattr(options, "poll_interval", 0.5))
        status_duration = _require_positive_float(
            "--status-poll-duration", getattr(options, "status_poll_duration", 1.0)
        )
        request_timeout = _require_positive_float(
            "--request-timeout", getattr(options, "request_timeout", 30.0)
        )
        verify_wait = _require_non_negative_float(
            "--verify-wait", getattr(options, "verify_wait", 15.0)
        )
        recovery_retry_interval = _require_non_negative_float(
            "--recovery-retry-interval",
            getattr(options, "recovery_retry_interval", 0.5),
        )
        unit_price = _normalize_unit_price(getattr(options, "unit_price", "19.99"))
    except ValueError as exc:
        _abort(str(exc))

    raw_recovery_retries = getattr(options, "recovery_retries", 5)
    if raw_recovery_retries is None:
        raw_recovery_retries = 5
    if (
        isinstance(raw_recovery_retries, bool)
        or not isinstance(raw_recovery_retries, int)
        or raw_recovery_retries < 0
    ):
        _abort("--recovery-retries must be a non-negative integer")
    recovery_retries = raw_recovery_retries

    inventory = getattr(options, "inventory", 50)
    if isinstance(inventory, bool) or int(inventory) < 1:
        _abort("--inventory must be a positive integer")
    inventory = int(inventory)

    raw_run_id = getattr(options, "run_id", None)
    run_id = str(raw_run_id).strip() if raw_run_id else _make_run_id()
    if not run_id:
        _abort("--run-id must not be blank")
    raw_sale_id = getattr(options, "sale_id", None)
    sale_id = str(raw_sale_id).strip() if raw_sale_id else f"sale-{run_id}"
    if not sale_id:
        _abort("--sale-id must not be blank")
    raw_sku = getattr(options, "sku", "SKU-1")
    sku = str(raw_sku).strip() if raw_sku else ""
    if not sku:
        _abort("--sku must not be blank")
    summary_json = getattr(options, "summary_json", None)
    if summary_json is not None:
        summary_json = str(summary_json).strip() or None

    options.num_users = users
    options.spawn_rate = spawn_rate
    options.host = base_url
    environment.host = base_url
    options.user_classes = [SCENARIO_CLASSES[scenario]]

    config = RunConfig(
        base_url=base_url,
        profile=profile.name,
        scenario=scenario,
        run_id=run_id,
        sale_id=sale_id,
        sku=sku,
        inventory=inventory,
        unit_price=unit_price,
        attempts=attempts,
        users=users,
        spawn_rate=spawn_rate,
        poll_timeout=poll_timeout,
        poll_interval=poll_interval,
        status_poll_duration=status_duration,
        request_timeout=request_timeout,
        summary_json=summary_json,
        verify_wait=verify_wait,
        poll_strategy=poll_strategy,
        recovery_retries=recovery_retries,
        recovery_retry_interval=recovery_retry_interval,
        fault_injection=fault_injection,
    )
    return config, scenario


@events.init.add_listener
def _on_init(environment, runner, **kwargs) -> None:
    options = getattr(environment, "parsed_options", None)
    if options is None:
        return
    config, scenario = _build_config(options, environment)
    selected_class = {
        "unique": UniquePurchaseUser,
        "duplicate": DuplicatePurchaseUser,
        "status": OrderStatusPollUser,
        "recovery": AmbiguousTimeoutRecoveryUser,
    }[scenario]
    environment.user_classes = [selected_class]
    selected_class.host = config.base_url

    state = LoadTestState(config)
    state.seed_response = _seed_inventory(config)
    if config.fault_injection is not None:
        state.fault_injection_response = _arm_fault_injection(config)
    environment.flashrush_state = state  # type: ignore[attr-defined]
    logger.info(
        "FlashRush local load test ready: profile=%s scenario=%s run_id=%s sale_id=%s "
        "sku=%s inventory=%s attempts=%s users=%s spawn_rate=%s poll_strategy=%s "
        "fault_injection=%s base_url=%s",
        config.profile,
        config.scenario,
        config.run_id,
        config.sale_id,
        config.sku,
        config.inventory,
        config.attempts,
        config.users,
        config.spawn_rate,
        config.poll_strategy,
        config.fault_injection,
        config.base_url,
    )


def _coordinator_stall_timeout(config: RunConfig) -> float:
    # Worst-case attempt time includes every sequential request timeout:
    # unique = POST + polling GETs (poll_timeout + 2*request_timeout),
    # duplicate = two POSTs + polling GETs (poll_timeout + 3*request_timeout),
    # status = POST + bounded polling GETs (status_poll_duration +
    # 2*request_timeout), recovery = initial POST + retry POSTs with their
    # intervals + polling GETs. Only abort when no claim/completion progress
    # happens for longer than any individual attempt could legitimately take.
    timeout = max(
        30.0,
        config.poll_timeout + (3.0 * config.request_timeout) + 15.0,
        config.status_poll_duration + (2.0 * config.request_timeout) + 15.0,
    )
    if config.scenario == "recovery":
        recovery_timeout = (
            config.poll_timeout
            + ((config.recovery_retries + 2) * config.request_timeout)
            + (
                (config.recovery_retries + 1)
                * max(config.recovery_retry_interval, 0.0)
            )
            + 15.0
        )
        timeout = max(timeout, recovery_timeout)
    return timeout


def _coordinator(environment, state: LoadTestState) -> None:
    runner = environment.runner
    if runner is None:
        return
    stall_timeout = _coordinator_stall_timeout(state.config)
    last_progress = time.monotonic()
    last_marker = state.progress_marker()
    stalled = False
    while not state.attempts_drained():
        gevent.sleep(0.02)
        marker = state.progress_marker()
        now = time.monotonic()
        if marker != last_marker:
            last_marker = marker
            last_progress = now
            continue
        if now - last_progress >= stall_timeout:
            stalled = True
            state.mark_coordinator_stalled()
            logger.error(
                "FlashRush coordinator made no attempt progress for %.1fs with "
                "%s/%s attempts claimed and %s in flight; ending run",
                now - last_progress,
                marker[0],
                state.config.attempts,
                marker[2],
            )
            break
    state.mark_finished()
    if not stalled:
        logger.info(
            "All %s FlashRush attempts completed and drained; ending Locust run",
            state.config.attempts,
        )
    runner.quit()


@events.test_start.add_listener
def _on_test_start(environment, **kwargs) -> None:
    state = getattr(environment, "flashrush_state", None)
    if not isinstance(state, LoadTestState):
        return
    state.mark_started()
    state.coordinator_greenlet = gevent.spawn(_coordinator, environment, state)


def _stats_snapshot(environment) -> dict:
    stats = environment.stats
    total = stats.total
    total_requests = int(total.num_requests)
    total_failures = int(total.num_failures)
    by_endpoint = []
    for entry in stats.entries.values():
        if not entry.num_requests and not entry.num_failures:
            continue
        p95 = entry.get_response_time_percentile(0.95) if entry.num_requests else 0
        by_endpoint.append(
            {
                "method": entry.method,
                "name": entry.name,
                "requests": int(entry.num_requests),
                "failures": int(entry.num_failures),
                "average_latency_ms": round(float(entry.avg_response_time), 2),
                "median_latency_ms": round(float(entry.median_response_time), 2),
                "p95_latency_ms": round(float(p95), 2),
            }
        )
    by_endpoint.sort(key=lambda item: (item["method"], item["name"]))
    total_p95 = total.get_response_time_percentile(0.95) if total_requests else 0
    return {
        "total_requests": total_requests,
        "successful_responses": max(total_requests - total_failures, 0),
        "failed_responses": total_failures,
        "average_latency_ms": round(float(total.avg_response_time), 2),
        "median_latency_ms": round(float(total.median_response_time), 2),
        "p95_latency_ms": round(float(total_p95), 2),
        "by_endpoint": by_endpoint,
    }


def _call_verification(state: LoadTestState, snapshot: dict) -> tuple[int | None, dict]:
    config = state.config
    payload = {
        "sale_id": config.sale_id,
        "sku": config.sku,
        "expected_order_ids": snapshot["expected_order_ids"],
        "expected_order_count": int(
            snapshot["counters"].get("orders_created", 0)
        )
        + int(snapshot["counters"].get("recovered_orders", 0)),
    }
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            f"{config.base_url}/_local/verify",
            json=payload,
            timeout=60.0,
        )
        try:
            body = response.json()
        except ValueError:
            body = {
                "ok": False,
                "error": "invalid_verify_response",
                "detail": response.text[:500],
            }
        if not isinstance(body, dict):
            body = {"ok": False, "error": "invalid_verify_response", "body": body}
        return int(response.status_code), body
    except requests.RequestException as exc:
        return None, {
            "ok": False,
            "error": "verify_request_failed",
            "message": str(exc),
        }
    finally:
        session.close()


def _verification_has_unfinished_orders(body: object) -> bool:
    if not isinstance(body, dict) or body.get("ok") is True:
        return False
    unfinished_orders = body.get("unfinished_orders")
    if isinstance(unfinished_orders, list) and unfinished_orders:
        return True
    unfinished_queued = body.get("unfinished_queued_orders")
    return isinstance(unfinished_queued, list) and bool(unfinished_queued)


def _call_verification_until_drained(
    state: LoadTestState, snapshot: dict
) -> tuple[int | None, dict]:
    """Poll verification briefly so async pipeline work can reach terminal.

    Client attempts in scenarios A/B already poll to terminal; this bounded
    wait covers status scenario windows and shutdown races without masking
    per-attempt timeouts (those remain recorded in counters/checks).
    """
    wait_seconds = max(float(state.config.verify_wait), 0.0)
    deadline = time.monotonic() + wait_seconds
    interval = max(min(state.config.poll_interval, 1.0), 0.05)
    while True:
        verify_status, verify_body = _call_verification(state, snapshot)
        if not _verification_has_unfinished_orders(verify_body):
            return verify_status, verify_body
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return verify_status, verify_body
        time.sleep(min(interval, remaining))


def _build_summary(environment, state: LoadTestState) -> dict:
    config = state.config
    snapshot = state.snapshot()
    counters = {
        name: int(snapshot["counters"].get(name, 0))
        for name in (*EVENT_COUNTERS, *FAILURE_COUNTERS)
    }
    outcomes = {
        str(name): int(count) for name, count in sorted(snapshot["outcomes"].items())
    }
    started = snapshot["started_monotonic"]
    finished = snapshot["finished_monotonic"]
    if started is not None and finished is not None:
        duration = max(finished - started, 1e-9)
    else:
        duration = 0.0

    http_snapshot = _stats_snapshot(environment)
    http_snapshot["throughput_requests_per_second"] = (
        round(http_snapshot["total_requests"] / duration, 2) if duration > 0 else 0.0
    )

    verify_status, verify_body = _call_verification_until_drained(state, snapshot)
    fault_injection_status = (
        _fetch_fault_status(config) if config.fault_injection is not None else None
    )
    verify_summary = verify_body.get("summary") if isinstance(verify_body, dict) else None
    if not isinstance(verify_summary, dict):
        verify_summary = {}
    verify_ok = bool(isinstance(verify_body, dict) and verify_body.get("ok") is True)
    unfinished_orders = (
        verify_body.get("unfinished_orders", [])
        if isinstance(verify_body, dict)
        else []
    )
    unfinished_queued_orders = (
        verify_body.get("unfinished_queued_orders", [])
        if isinstance(verify_body, dict)
        else []
    )
    expected_order_count = (
        counters["orders_created"] + counters["recovered_orders"]
    )
    initial_ambiguous_requests = (
        counters["initial_timeout_failures"]
        + counters["initial_transport_disconnects"]
        + counters["initial_ambiguous_503_responses"]
    )
    recovery_outcomes = (
        counters["successful_duplicate_recoveries"]
        + counters["unrecovered_failures"]
    )
    if config.fault_injection is None:
        fault_injection_exercised = True
    else:
        fault_body = (
            fault_injection_status.get("body")
            if isinstance(fault_injection_status, dict)
            else None
        )
        fault_injection_exercised = bool(
            isinstance(fault_injection_status, dict)
            and fault_injection_status.get("ok") is True
            and isinstance(fault_body, dict)
            and fault_body.get("mode") == config.fault_injection
            and fault_body.get("drop_order_responses_injected") == config.attempts
            and initial_ambiguous_requests > 0
        )

    checks = {
        "coordinator_did_not_stall": not snapshot.get("coordinator_stalled", False),
        "all_attempts_claimed": snapshot["attempts_claimed"] == config.attempts,
        "all_attempts_completed": snapshot["attempts_completed"] == config.attempts,
        "no_in_flight_attempts": snapshot["attempts_in_flight"] == 0,
        "no_post_failures": counters["post_failures"] == 0,
        "no_duplicate_replay_failures": counters["duplicate_replay_failures"] == 0,
        "no_status_poll_failures": counters["status_poll_failures"] == 0,
        "no_poll_timeouts": counters["poll_timeouts"] == 0,
        "no_invalid_responses": counters["invalid_responses"] == 0,
        "no_unexpected_404_responses": counters["unexpected_404_responses"] == 0,
        "no_unexpected_5xx_responses": counters["unexpected_5xx_responses"] == 0,
        "no_unexpected_errors": counters["unexpected_errors"] == 0,
        "no_http_failed_responses": http_snapshot["failed_responses"] == 0,
        "no_recovery_failures": counters["recovery_failures"] == 0,
        "no_unrecovered_failures": counters["unrecovered_failures"] == 0,
        "all_ambiguous_requests_recovered": (
            counters["successful_duplicate_recoveries"]
            == initial_ambiguous_requests
        ),
        "recovery_counts_consistent": (
            recovery_outcomes == initial_ambiguous_requests
        ),
        "fault_injection_exercised": fault_injection_exercised,
        "inventory_verification_ok": verify_ok,
    }
    ok = all(checks.values())

    http_acceptance = {
        "orders_created": counters["orders_created"],
        "expected_order_count": expected_order_count,
        "duplicate_replays_verified": counters["duplicate_replays_verified"],
        "post_failures": counters["post_failures"],
        "duplicate_replay_failures": counters["duplicate_replay_failures"],
    }
    ambiguous_recovery = {
        "initial_ambiguous_requests": initial_ambiguous_requests,
        "initial_timeout_failures": counters["initial_timeout_failures"],
        "initial_transport_disconnects": counters["initial_transport_disconnects"],
        "initial_ambiguous_503_responses": counters[
            "initial_ambiguous_503_responses"
        ],
        "ambiguous_http_requests": counters["ambiguous_http_requests"],
        "recovery_retry_requests": counters["recovery_retry_requests"],
        "successful_duplicate_recoveries": counters[
            "successful_duplicate_recoveries"
        ],
        "recovered_orders": counters["recovered_orders"],
        "recovered_ambiguous_http_failures": counters[
            "recovered_ambiguous_http_failures"
        ],
        "retry_transport_failures": counters["retry_transport_failures"],
        "retry_ambiguous_503_responses": counters[
            "retry_ambiguous_503_responses"
        ],
        "unrecovered_failures": counters["unrecovered_failures"],
        "recovery_failures": counters["recovery_failures"],
    }
    async_processing = {
        "attempts_claimed": snapshot["attempts_claimed"],
        "attempts_completed": snapshot["attempts_completed"],
        "attempts_in_flight": snapshot["attempts_in_flight"],
        "poll_timeouts": counters["poll_timeouts"],
        "status_poll_failures": counters["status_poll_failures"],
        "invalid_responses": counters["invalid_responses"],
        "unexpected_404_responses": counters["unexpected_404_responses"],
        "unexpected_5xx_responses": counters["unexpected_5xx_responses"],
        "unexpected_errors": counters["unexpected_errors"],
        "unfinished_orders": unfinished_orders,
        "unfinished_queued_orders": unfinished_queued_orders,
        "unfinished_orders_count": len(unfinished_orders)
        if isinstance(unfinished_orders, list)
        else None,
        "unfinished_queued_orders_count": len(unfinished_queued_orders)
        if isinstance(unfinished_queued_orders, list)
        else None,
    }
    final_outcomes = {
        "orders_total": verify_summary.get("orders_total"),
        "server_committed_orders": verify_summary.get("orders_total"),
        "orders_terminal": verify_summary.get("orders_terminal"),
        "terminal_orders": verify_summary.get("orders_terminal"),
        "confirmed": verify_summary.get("orders_confirmed"),
        "rejected_out_of_stock": verify_summary.get("orders_rejected_out_of_stock"),
        "rejected_price_changed": verify_summary.get("orders_rejected_price_changed"),
        "queued": verify_summary.get("orders_queued"),
        "client_observed_attempt_outcomes": outcomes,
    }
    return {
        "local_harness_only": True,
        "warning": LOCAL_WARNING,
        "ok": ok,
        "run_id": config.run_id,
        "sale_id": config.sale_id,
        "sku": config.sku,
        "scenario": config.scenario,
        "profile": config.profile,
        "base_url": config.base_url,
        "users": config.users,
        "spawn_rate": config.spawn_rate,
        "started_at": snapshot["started_at"],
        "duration_seconds": round(duration, 4),
        "run_config": asdict(config),
        "http": http_snapshot,
        "http_acceptance": http_acceptance,
        "ambiguous_recovery": ambiguous_recovery,
        "async_processing": async_processing,
        "final_outcomes": final_outcomes,
        "attempt_outcomes": outcomes,
        "checks": checks,
        "verification": verify_body,
        "verification_http_status": verify_status,
        "seed_response": state.seed_response,
        "fault_injection_response": state.fault_injection_response,
        "fault_injection_status": fault_injection_status,
    }


def _print_summary(summary: dict) -> None:
    http = summary["http"]
    acceptance = summary["http_acceptance"]
    processing = summary["async_processing"]
    final = summary["final_outcomes"]
    print("\n" + "=" * 78)
    print("FlashRush local load-test summary (local Moto harness, NOT AWS throughput)")
    print(
        f"run_id={summary['run_id']} sale_id={summary['sale_id']} sku={summary['sku']} "
        f"scenario={summary['scenario']} profile={summary['profile']}"
    )
    print(
        f"HTTP: total={http['total_requests']} successful={http['successful_responses']} "
        f"failed={http['failed_responses']} throughput={http['throughput_requests_per_second']} req/s"
    )
    print(
        f"HTTP latency ms: avg={http['average_latency_ms']} "
        f"median={http['median_latency_ms']} p95={http['p95_latency_ms']}"
    )
    recovery = summary["ambiguous_recovery"]
    print(
        "HTTP acceptance: orders_created="
        f"{acceptance['orders_created']} expected_order_count="
        f"{acceptance['expected_order_count']} duplicate_replays_verified="
        f"{acceptance['duplicate_replays_verified']} post_failures="
        f"{acceptance['post_failures']} duplicate_replay_failures="
        f"{acceptance['duplicate_replay_failures']}"
    )
    print(
        "Ambiguous recovery: initial_timeout_failures="
        f"{recovery['initial_timeout_failures']} initial_transport_disconnects="
        f"{recovery['initial_transport_disconnects']} "
        f"initial_ambiguous_503_responses={recovery['initial_ambiguous_503_responses']} "
        f"ambiguous_http_requests={recovery['ambiguous_http_requests']} "
        f"recovery_retry_requests={recovery['recovery_retry_requests']} "
        f"successful_duplicate_recoveries={recovery['successful_duplicate_recoveries']} "
        f"unrecovered_failures={recovery['unrecovered_failures']}"
    )
    print(
        f"Async processing: claimed={processing['attempts_claimed']} "
        f"completed={processing['attempts_completed']} poll_timeouts={processing['poll_timeouts']} "
        f"status_poll_failures={processing['status_poll_failures']} "
        f"unexpected_404={processing['unexpected_404_responses']} "
        f"unexpected_5xx={processing['unexpected_5xx_responses']} "
        f"unfinished_orders={processing['unfinished_orders_count']}"
    )
    print(
        f"Final outcomes (verified DB): server_committed_orders="
        f"{final['server_committed_orders']} terminal_orders={final['terminal_orders']} "
        f"confirmed={final['confirmed']} "
        f"rejected_out_of_stock={final['rejected_out_of_stock']} "
        f"rejected_price_changed={final['rejected_price_changed']} queued={final['queued']} "
        f"total={final['orders_total']}"
    )
    print(f"Verification: {'PASS' if summary['checks']['inventory_verification_ok'] else 'FAIL'}")
    for name, passed in summary["checks"].items():
        if not passed:
            print(f"  FAILED CHECK: {name}")
    print(f"Overall: {'PASS' if summary['ok'] else 'FAIL'}")
    print("=" * 78, flush=True)


def _finalize(environment, state: LoadTestState) -> dict:
    with state._lock:
        if state.finalized and state.summary is not None:
            return state.summary
        state.finalized = True
        if state.finished_monotonic is None:
            state.finished_monotonic = time.monotonic()
        state.finished_monotonic = state.finished_monotonic
    summary = _build_summary(environment, state)
    summary_path = state.config.summary_json
    if summary_path:
        path = Path(summary_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(summary, indent=2, sort_keys=True, default=str) + "\n",
                encoding="utf-8",
            )
        except OSError as exc:
            logger.error("Could not write summary JSON to %s: %s", path, exc)
            summary["checks"]["summary_json_written"] = False
            summary["ok"] = False
        else:
            summary["checks"]["summary_json_written"] = True
    state.summary = summary
    _print_summary(summary)
    return summary


@events.quitting.add_listener
def _on_quitting(environment, **kwargs) -> None:
    state = getattr(environment, "flashrush_state", None)
    if not isinstance(state, LoadTestState):
        return
    summary = _finalize(environment, state)
    if not summary["ok"]:
        environment.process_exit_code = 1
