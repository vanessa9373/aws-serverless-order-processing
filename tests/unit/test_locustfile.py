"""Unit tests for loadtests/locustfile.py behavior and reporting.

Locust is a load-test-only dependency. Locally the module is skipped when it
is not installed; CI sets FLASHRUSH_REQUIRE_LOCUST=1 and installs
requirements-loadtest.txt so these tests fail instead of silently skipping.
These tests never open network connections except to local fakes.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT_DIR = Path(__file__).resolve().parents[2]
LOCUSTFILE = ROOT_DIR / "loadtests" / "locustfile.py"


@pytest.fixture(scope="module")
def locustfile():
    os.environ.setdefault("LOCUST_SKIP_MONKEY_PATCH", "1")
    if os.environ.get("FLASHRUSH_REQUIRE_LOCUST") == "1":
        if importlib.util.find_spec("locust") is None:
            pytest.fail("Locust is required when FLASHRUSH_REQUIRE_LOCUST=1")
    else:
        pytest.importorskip("locust")
    spec = importlib.util.spec_from_file_location("flashrush_locustfile", LOCUSTFILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeResponse:
    def __init__(
        self, status_code=200, body=None, *, json_error=None, text="", error=None
    ):
        self.status_code = status_code
        self._body = body
        self._json_error = json_error
        self.text = text
        self.error = error
        self.failures: list[object] = []
        self.success_calls = 0

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._body

    def failure(self, message: str) -> None:
        self.failures.append(message)

    def success(self) -> None:
        self.success_calls += 1


class _ResponseContext:
    def __init__(self, response: FakeResponse):
        self.response = response

    def __enter__(self) -> FakeResponse:
        return self.response

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class FakeClient:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []
        self.response_objects: list[FakeResponse] = []

    def _request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError(f"unexpected {method} {url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        self.response_objects.append(item)
        return _ResponseContext(item)

    def post(self, url: str, **kwargs):
        return self._request("POST", url, **kwargs)

    def get(self, url: str, **kwargs):
        return self._request("GET", url, **kwargs)


class FakeStatsEntry:
    def __init__(
        self,
        method: str,
        name: str,
        *,
        requests: int = 0,
        failures: int = 0,
        avg_ms: float = 0.0,
        median_ms: float = 0.0,
        p95_ms: float = 0.0,
    ):
        self.method = method
        self.name = name
        self.num_requests = requests
        self.num_failures = failures
        self.avg_response_time = avg_ms
        self.median_response_time = median_ms
        self._p95_ms = p95_ms

    def get_response_time_percentile(self, percentile: float) -> float:
        assert percentile == 0.95
        return self._p95_ms


class FakeStats:
    def __init__(self, total: FakeStatsEntry, entries: dict | None = None):
        self.total = total
        self.entries = entries or {}


class FakeEnvironment:
    def __init__(self, stats: FakeStats):
        self.stats = stats
        self.process_exit_code = None


def _make_config(locustfile, **overrides):
    values = {
        "base_url": "http://127.0.0.1:8000",
        "profile": "smoke",
        "scenario": "unique",
        "run_id": "run-1",
        "sale_id": "sale-run-1",
        "sku": "SKU-1",
        "inventory": 2,
        "unit_price": "19.99",
        "attempts": 2,
        "users": 1,
        "spawn_rate": 1.0,
        "poll_timeout": 0.05,
        "poll_interval": 0.001,
        "status_poll_duration": 0.01,
        "request_timeout": 1.0,
        "summary_json": None,
        "verify_wait": 0.0,
    }
    values.update(overrides)
    return locustfile.RunConfig(**values)


def _make_state(locustfile, **overrides):
    return locustfile.LoadTestState(_make_config(locustfile, **overrides))


def _make_options(locustfile, **overrides):
    values = {
        "load_profile": "smoke",
        "scenario": None,
        "run_id": None,
        "sale_id": None,
        "sku": "SKU-1",
        "inventory": 50,
        "unit_price": "19.99",
        "attempts": None,
        "num_users": None,
        "spawn_rate": None,
        "poll_timeout": 30.0,
        "poll_interval": 0.5,
        "status_poll_duration": 1.0,
        "request_timeout": 30.0,
        "verify_wait": 15.0,
        "summary_json": None,
        "poll_strategy": None,
        "recovery_retries": 5,
        "recovery_retry_interval": 0.5,
        "fault_injection": None,
        "host": "http://127.0.0.1:8000",
        "user_classes": [],
        "master": False,
        "worker": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _verification_body(locustfile, *, ok=True, summary=None):
    return {
        "ok": ok,
        "checks": {"all": ok},
        "errors": [] if ok else ["problem"],
        "summary": summary
        if summary is not None
        else {
            "orders_total": 2,
            "orders_terminal": 2,
            "orders_confirmed": 2,
            "orders_rejected_out_of_stock": 0,
            "orders_rejected_price_changed": 0,
            "orders_queued": 0,
        },
        "unfinished_orders": [] if ok else ["order-queued"],
        "unfinished_queued_orders": [] if ok else ["order-queued"],
    }


def test_profiles_and_required_profile_values(locustfile):
    assert locustfile.PROFILES == {
        "smoke": locustfile.Profile("smoke", 25, 10.0, 100),
        "test1": locustfile.Profile("test1", 50, 10.0, 500),
        "test2": locustfile.Profile("test2", 100, 20.0, 1000),
        "test3": locustfile.Profile("test3", 200, 25.0, 2500),
        "final": locustfile.Profile("final", 200, 25.0, 5000),
        "submit-only": locustfile.Profile(
            "submit-only",
            200,
            25.0,
            2500,
            scenario="unique",
            poll_strategy="none",
        ),
        "submit-poll": locustfile.Profile(
            "submit-poll",
            50,
            10.0,
            500,
            scenario="unique",
            poll_strategy="backoff",
        ),
        "duplicate-recovery": locustfile.Profile(
            "duplicate-recovery",
            25,
            5.0,
            100,
            scenario="recovery",
            poll_strategy="backoff",
            fault_injection="drop_order_response_after_commit",
        ),
        "status-only": locustfile.Profile(
            "status-only",
            100,
            20.0,
            1000,
            scenario="status",
        ),
    }


def test_build_config_defaults_to_smoke_and_overrides(locustfile, monkeypatch):
    monkeypatch.setattr(locustfile, "_make_run_id", lambda: "20260101T000000Z-abcd1234")
    options = _make_options(locustfile, host=None)
    environment = SimpleNamespace(host=None)

    config, scenario = locustfile._build_config(options, environment)

    assert scenario == "unique"
    assert config.profile == "smoke"
    assert config.users == 25
    assert config.spawn_rate == 10.0
    assert config.attempts == 100
    assert config.base_url == locustfile.DEFAULT_HOST
    assert config.run_id == "20260101T000000Z-abcd1234"
    assert config.sale_id == "sale-20260101T000000Z-abcd1234"
    assert config.sku == "SKU-1"
    assert config.unit_price == "19.99"
    assert config.poll_timeout == 30.0
    assert config.poll_interval == 0.5
    assert config.status_poll_duration == 1.0
    assert config.request_timeout == 30.0
    assert config.verify_wait == 15.0
    assert config.poll_strategy == "fixed"
    assert config.recovery_retries == 5
    assert config.recovery_retry_interval == 0.5
    assert config.fault_injection is None
    assert options.num_users == 25
    assert options.spawn_rate == 10.0
    assert options.host == locustfile.DEFAULT_HOST
    assert options.user_classes == ["UniquePurchaseUser"]
    assert environment.host == locustfile.DEFAULT_HOST

    override_options = _make_options(
        locustfile,
        load_profile="test2",
        scenario="b",
        run_id="run-custom",
        sale_id="sale-custom",
        sku="SKU-CUSTOM",
        inventory=3,
        unit_price="5",
        attempts=7,
        num_users=4,
        spawn_rate=2.5,
        poll_timeout=5.0,
        poll_interval=0.05,
        status_poll_duration=0.25,
        request_timeout=3.0,
        summary_json="results/custom.json",
        host="http://localhost:8123/",
    )
    override_config, override_scenario = locustfile._build_config(
        override_options, SimpleNamespace(host=None)
    )

    assert override_scenario == "duplicate"
    assert override_config.profile == "test2"
    assert override_config.base_url == "http://localhost:8123"
    assert override_config.users == 4
    assert override_config.spawn_rate == 2.5
    assert override_config.attempts == 7
    assert override_config.sale_id == "sale-custom"
    assert override_config.sku == "SKU-CUSTOM"
    assert override_config.inventory == 3
    assert override_config.unit_price == "5.00"
    assert override_config.summary_json == "results/custom.json"
    assert override_options.user_classes == ["DuplicatePurchaseUser"]


@pytest.mark.parametrize(
    ("profile_name", "users", "spawn_rate", "attempts"),
    [
        ("smoke", 25, 10.0, 100),
        ("test1", 50, 10.0, 500),
        ("test2", 100, 20.0, 1000),
        ("test3", 200, 25.0, 2500),
        ("final", 200, 25.0, 5000),
    ],
)
def test_build_config_profile_defaults(locustfile, profile_name, users, spawn_rate, attempts):
    options = _make_options(locustfile, load_profile=profile_name, run_id="run-profile")
    config, scenario = locustfile._build_config(options, SimpleNamespace(host=None))
    assert (config.profile, config.users, config.spawn_rate, config.attempts) == (
        profile_name,
        users,
        spawn_rate,
        attempts,
    )
    assert scenario == "unique"


@pytest.mark.parametrize(
    (
        "profile_name",
        "expected_scenario",
        "expected_poll_strategy",
        "expected_fault_injection",
        "expected_class",
    ),
    [
        ("submit-only", "unique", "none", None, "UniquePurchaseUser"),
        ("submit-poll", "unique", "backoff", None, "UniquePurchaseUser"),
        (
            "duplicate-recovery",
            "recovery",
            "backoff",
            "drop_order_response_after_commit",
            "AmbiguousTimeoutRecoveryUser",
        ),
        ("status-only", "status", "fixed", None, "OrderStatusPollUser"),
    ],
)
def test_new_profiles_select_focused_scenarios_and_options(
    locustfile,
    profile_name,
    expected_scenario,
    expected_poll_strategy,
    expected_fault_injection,
    expected_class,
):
    options = _make_options(locustfile, load_profile=profile_name, run_id="run-focused")
    config, scenario = locustfile._build_config(options, SimpleNamespace(host=None))

    assert scenario == expected_scenario
    assert config.profile == profile_name
    assert config.poll_strategy == expected_poll_strategy
    assert config.fault_injection == expected_fault_injection
    assert options.user_classes == [expected_class]


def test_profile_options_can_be_overridden_or_disabled(locustfile):
    options = _make_options(
        locustfile,
        load_profile="submit-only",
        poll_strategy="fixed",
        run_id="run-override",
    )
    config, scenario = locustfile._build_config(options, SimpleNamespace(host=None))
    assert scenario == "unique"
    assert config.poll_strategy == "fixed"

    recovery_options = _make_options(
        locustfile,
        load_profile="duplicate-recovery",
        scenario="unique",
        run_id="run-no-recovery",
    )
    recovery_config, recovery_scenario = locustfile._build_config(
        recovery_options, SimpleNamespace(host=None)
    )
    assert recovery_scenario == "unique"
    assert recovery_config.fault_injection is None

    no_fault_options = _make_options(
        locustfile,
        load_profile="duplicate-recovery",
        fault_injection="none",
        run_id="run-no-fault",
    )
    no_fault_config, no_fault_scenario = locustfile._build_config(
        no_fault_options, SimpleNamespace(host=None)
    )
    assert no_fault_scenario == "recovery"
    assert no_fault_config.fault_injection is None


def test_validate_base_url_and_unit_price(locustfile):
    assert locustfile._validate_base_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    assert locustfile._validate_base_url("http://localhost:8123/") == "http://localhost:8123"
    assert locustfile._validate_base_url("HTTP://127.0.0.1:8000") == "HTTP://127.0.0.1:8000"

    for invalid in (
        "http://example.com",
        "https://127.0.0.1:8000",
        "https://10.0.0.5:8000",
        "http://[::1]:8000",
        "http://user:pass@127.0.0.1:8000",
        "http://127.0.0.1:notaport",
        "http://127.0.0.1:8000/path",
        "http://127.0.0.1:8000?x=1",
        "http://127.0.0.1:8000#frag",
        "ftp://127.0.0.1:8000",
        "127.0.0.1:8000",
        "",
    ):
        with pytest.raises(ValueError):
            locustfile._validate_base_url(invalid)

    assert locustfile._normalize_unit_price("5") == "5.00"
    assert locustfile._normalize_unit_price("19.995") == "20.00"
    for invalid in ("0", "-1", "abc", "NaN", "Infinity", "0.001"):
        with pytest.raises(ValueError):
            locustfile._normalize_unit_price(invalid)


def test_scenario_selection_and_validation(locustfile):
    assert locustfile._normalize_scenario(None) == "unique"
    assert locustfile._normalize_scenario("A") == "unique"
    assert locustfile._normalize_scenario(" B ") == "duplicate"
    assert locustfile._normalize_scenario("c") == "status"
    assert locustfile._normalize_scenario("duplicate") == "duplicate"
    assert locustfile._normalize_scenario("D") == "recovery"
    assert locustfile._normalize_scenario("ambiguous-timeout") == "recovery"
    assert locustfile._normalize_scenario("duplicate-recovery") == "recovery"
    with pytest.raises(ValueError):
        locustfile._normalize_scenario("unknown")

    assert (
        locustfile._resolve_selection(SimpleNamespace(user_classes=[], scenario=None))
        == "unique"
    )
    assert (
        locustfile._resolve_selection(SimpleNamespace(user_classes=[], scenario="status"))
        == "status"
    )
    assert (
        locustfile._resolve_selection(
            SimpleNamespace(user_classes=[], scenario=None),
            default_scenario="recovery",
        )
        == "recovery"
    )
    assert (
        locustfile._resolve_selection(
            SimpleNamespace(user_classes=["DuplicatePurchaseUser"], scenario=None)
        )
        == "duplicate"
    )
    assert (
        locustfile._resolve_selection(
            SimpleNamespace(user_classes=["DuplicatePurchaseUser"], scenario="b")
        )
        == "duplicate"
    )
    assert (
        locustfile._resolve_selection(
            SimpleNamespace(user_classes=["AmbiguousTimeoutRecoveryUser"], scenario=None)
        )
        == "recovery"
    )

    for options in (
        SimpleNamespace(user_classes=["UniquePurchaseUser", "OrderStatusPollUser"], scenario=None),
        SimpleNamespace(user_classes=["NotAUser"], scenario=None),
        SimpleNamespace(user_classes=["UniquePurchaseUser"], scenario="duplicate"),
    ):
        with pytest.raises(SystemExit) as exc_info:
            locustfile._resolve_selection(options)
        assert exc_info.value.code == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"host": "http://example.com"},
        {"master": True},
        {"worker": True},
        {"num_users": 0},
        {"num_users": True},
        {"attempts": 0},
        {"spawn_rate": 0},
        {"poll_timeout": 0},
        {"poll_interval": 0},
        {"status_poll_duration": 0},
        {"request_timeout": 0},
        {"verify_wait": -1},
        {"verify_wait": float("nan")},
        {"inventory": 0},
        {"unit_price": "0"},
        {"run_id": "   "},
        {"sale_id": "   "},
        {"sku": "   "},
        {"load_profile": "unknown"},
        {"poll_strategy": "unknown"},
        {"recovery_retries": -1},
        {"recovery_retries": True},
        {"recovery_retry_interval": -0.1},
        {"recovery_retry_interval": float("nan")},
        {
            "scenario": "unique",
            "fault_injection": "drop_order_response_after_commit",
        },
        {"fault_injection": "unsupported_fault"},
    ],
)
def test_build_config_rejects_invalid_options(locustfile, overrides):
    options = _make_options(locustfile, **overrides)
    with pytest.raises(SystemExit) as exc_info:
        locustfile._build_config(options, SimpleNamespace(host=None))
    assert exc_info.value.code == 2


def test_post_order_validates_response_and_headers(locustfile):
    state = _make_state(locustfile, sale_id="sale/with space")
    valid = FakeResponse(202, {"order_id": "order-1", "status": "queued", "duplicate": False})
    user = SimpleNamespace(client=FakeClient([valid]))

    result = locustfile._post_order(
        user,
        state,
        {"items": [{"sku": "SKU-1", "quantity": 1}]},
        "idem-1",
        subject="customer-1",
        expect_status=202,
        expect_duplicate=False,
    )

    assert result.accepted is True
    assert result.status_code == 202
    assert valid.success_calls == 1
    assert valid.failures == []
    method, url, kwargs = user.client.calls[0]
    assert method == "POST"
    assert url == "/sales/sale%2Fwith%20space/orders"
    assert kwargs["headers"]["Idempotency-Key"] == "idem-1"
    assert kwargs["headers"]["Accept"] == "application/json"
    assert kwargs["headers"]["Authorization"] == "Bearer local:customer-1"
    assert "customer_id" not in kwargs["json"]
    assert kwargs["name"] == "POST /sales/{sale_id}/orders"
    assert kwargs["catch_response"] is True
    assert kwargs["timeout"] == 1.0


def test_duplicate_post_order_validation(locustfile):
    state = _make_state(locustfile)
    body = {"order_id": "order-1", "status": "queued", "duplicate": True}
    response = FakeResponse(200, body)
    user = SimpleNamespace(client=FakeClient([response]))

    result = locustfile._post_order(
        user,
        state,
        {},
        "idem-1",
        subject="customer-1",
        expect_status=200,
        expect_duplicate=True,
        expected_order_id="order-1",
    )

    assert result.accepted is True
    assert response.success_calls == 1


@pytest.mark.parametrize(
    ("status_code", "body", "json_error", "expect_duplicate", "expected_order_id", "error_kind"),
    [
        (500, {"error": "server_error"}, None, False, None, "http_error"),
        (404, {"error": "not_found"}, None, False, None, "http_error"),
        (202, None, ValueError("bad json"), False, None, "invalid_response"),
        (202, ["not", "object"], None, False, None, "invalid_response"),
        (202, {"status": "queued", "duplicate": False}, None, False, None, "invalid_response"),
        (
            202,
            {"order_id": "o-1", "status": "nope", "duplicate": False},
            None,
            False,
            None,
            "invalid_response",
        ),
        (
            202,
            {"order_id": "o-1", "status": "confirmed", "duplicate": False},
            None,
            False,
            None,
            "invalid_response",
        ),
        (
            202,
            {"order_id": "o-1", "status": "queued", "duplicate": True},
            None,
            False,
            None,
            "invalid_response",
        ),
        (
            200,
            {"order_id": "o-1", "status": "queued", "duplicate": False},
            None,
            True,
            "o-1",
            "invalid_response",
        ),
        (
            200,
            {"order_id": "o-2", "status": "queued", "duplicate": True},
            None,
            True,
            "o-1",
            "duplicate_mismatch",
        ),
    ],
)
def test_post_order_reports_invalid_or_failed_responses(
    locustfile,
    status_code,
    body,
    json_error,
    expect_duplicate,
    expected_order_id,
    error_kind,
):
    state = _make_state(locustfile)
    response = FakeResponse(status_code, body, json_error=json_error)
    user = SimpleNamespace(client=FakeClient([response]))
    expect_status = 200 if expect_duplicate else 202

    result = locustfile._post_order(
        user,
        state,
        {},
        "idem-1",
        subject="customer-1",
        expect_status=expect_status,
        expect_duplicate=expect_duplicate,
        expected_order_id=expected_order_id,
    )

    assert result.accepted is False
    assert result.error_kind == error_kind
    assert result.error
    assert response.success_calls == 0
    assert len(response.failures) == 1


def test_post_failure_counter_classification(locustfile):
    state = _make_state(locustfile)
    locustfile._record_post_failure(
        state, locustfile.PostResult(False, 404, None, "http_error", "missing"), "post_failures"
    )
    locustfile._record_post_failure(
        state, locustfile.PostResult(False, 503, None, "http_error", "down"), "post_failures"
    )
    locustfile._record_post_failure(
        state,
        locustfile.PostResult(False, 202, {}, "invalid_response", "bad"),
        "duplicate_replay_failures",
    )
    assert state.counters["post_failures"] == 2
    assert state.counters["duplicate_replay_failures"] == 1
    assert state.counters["unexpected_404_responses"] == 1
    assert state.counters["unexpected_5xx_responses"] == 1
    assert state.counters["invalid_responses"] == 1


def test_fetch_order_status_valid_and_failure_classification(locustfile):
    state = _make_state(locustfile)
    response = FakeResponse(200, {"order_id": "order/1", "status": "queued"})
    user = SimpleNamespace(client=FakeClient([response]))

    result = locustfile._fetch_order_status(user, state, "order/1", "customer-1")

    assert result.ok is True
    assert result.order_status == "queued"
    assert response.success_calls == 1
    method, url, kwargs = user.client.calls[0]
    assert method == "GET"
    assert url == "/orders/order%2F1"
    assert kwargs["name"] == "GET /orders/{order_id}"
    assert kwargs["catch_response"] is True
    assert kwargs["headers"]["Authorization"] == "Bearer local:customer-1"

    for status_code, body, json_error, error_kind in (
        (404, {"error": "order_not_found"}, None, "http_error"),
        (502, {"error": "server_error"}, None, "http_error"),
        (200, None, ValueError("bad json"), "invalid_response"),
        (200, {"order_id": "other", "status": "queued"}, None, "invalid_response"),
        (200, {"order_id": "order-1", "status": "bogus"}, None, "invalid_response"),
    ):
        failure_response = FakeResponse(status_code, body, json_error=json_error)
        failure_user = SimpleNamespace(client=FakeClient([failure_response]))
        failure_state = _make_state(locustfile)
        failure = locustfile._fetch_order_status(
            failure_user, failure_state, "order-1", "customer-1"
        )
        assert failure.ok is False
        assert failure.error_kind == error_kind
        assert failure_response.failures
        assert failure_response.success_calls == 0
        locustfile._record_status_failure(failure_state, failure)
        assert failure_state.counters["status_poll_failures"] == 1
        if status_code == 404:
            assert failure_state.counters["unexpected_404_responses"] == 1
        elif status_code >= 500:
            assert failure_state.counters["unexpected_5xx_responses"] == 1
        if error_kind == "invalid_response":
            assert failure_state.counters["invalid_responses"] == 1


def test_poll_until_terminal_success_timeout_and_failure(locustfile):
    state = _make_state(locustfile, poll_timeout=0.02, poll_interval=0.001)
    user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(200, {"order_id": "order-1", "status": "queued"}),
                FakeResponse(200, {"order_id": "order-1", "status": "confirmed"}),
            ]
        )
    )
    assert locustfile._poll_until_terminal(user, state, "order-1", "customer-1") == "confirmed"
    assert state.counters["poll_timeouts"] == 0

    timeout_state = _make_state(locustfile, poll_timeout=0.01, poll_interval=0.001)
    timeout_user = SimpleNamespace(
        client=FakeClient([FakeResponse(200, {"order_id": "o-1", "status": "queued"}) for _ in range(10)])
    )
    assert (
        locustfile._poll_until_terminal(timeout_user, timeout_state, "o-1", "customer-1")
        == "poll_timeout"
    )
    assert timeout_state.counters["poll_timeouts"] == 1

    failure_state = _make_state(locustfile)
    failure_user = SimpleNamespace(
        client=FakeClient([FakeResponse(404, {"error": "order_not_found"})])
    )
    assert (
        locustfile._poll_until_terminal(failure_user, failure_state, "missing", "customer-1")
        == "poll_failed"
    )
    assert failure_state.counters["status_poll_failures"] == 1
    assert failure_state.counters["unexpected_404_responses"] == 1


def test_unique_purchase_scenario_tracks_order_and_outcome(locustfile):
    state = _make_state(locustfile)
    user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(202, {"order_id": "order-u1", "status": "queued", "duplicate": False}),
                FakeResponse(200, {"order_id": "order-u1", "status": "confirmed"}),
            ]
        )
    )

    outcome = locustfile._execute_unique_purchase(user, state, 1)

    assert outcome == "confirmed"
    assert state.counters["orders_created"] == 1
    assert list(state.expected_order_ids) == ["order-u1"]
    post_call = user.client.calls[0][2]
    post_payload = post_call["json"]
    assert post_payload == {"items": [{"sku": "SKU-1", "quantity": 1}]}
    idempotency_key = post_call["headers"]["Idempotency-Key"]
    assert idempotency_key.startswith("run-1-idempotency-1-")
    token = idempotency_key.rsplit("-", 1)[-1]
    expected_auth = f"Bearer local:run-1-customer-1-{token}"
    assert post_call["headers"]["Authorization"] == expected_auth
    assert user.client.calls[1][2]["headers"]["Authorization"] == expected_auth


def test_unique_purchase_post_failure_is_counted(locustfile):
    state = _make_state(locustfile)
    user = SimpleNamespace(client=FakeClient([FakeResponse(503, {"error": "unavailable"})]))

    outcome = locustfile._execute_unique_purchase(user, state, 1)

    assert outcome == "post_failed"
    assert state.counters["post_failures"] == 1
    assert state.counters["unexpected_5xx_responses"] == 1
    assert state.counters["orders_created"] == 0
    assert list(state.expected_order_ids) == []


def test_duplicate_purchase_scenario_verifies_replay_and_one_order(locustfile):
    state = _make_state(locustfile)
    payload_response = FakeResponse(
        202, {"order_id": "order-d1", "status": "queued", "duplicate": False}
    )
    replay_response = FakeResponse(
        200, {"order_id": "order-d1", "status": "queued", "duplicate": True}
    )
    user = SimpleNamespace(
        client=FakeClient(
            [
                payload_response,
                replay_response,
                FakeResponse(200, {"order_id": "order-d1", "status": "rejected_out_of_stock"}),
            ]
        )
    )

    outcome = locustfile._execute_duplicate_purchase(user, state, 1)

    assert outcome == "rejected_out_of_stock"
    assert state.counters["orders_created"] == 1
    assert state.counters["duplicate_replays_verified"] == 1
    assert list(state.expected_order_ids) == ["order-d1"]
    first_call = user.client.calls[0][2]
    replay_call = user.client.calls[1][2]
    assert first_call["json"] == replay_call["json"]
    assert first_call["headers"]["Idempotency-Key"] == replay_call["headers"]["Idempotency-Key"]
    assert first_call["headers"]["Authorization"] == replay_call["headers"]["Authorization"]
    assert user.client.calls[2][2]["headers"]["Authorization"] == first_call["headers"]["Authorization"]
    assert "customer_id" not in first_call["json"]


def test_duplicate_purchase_replay_mismatch_is_reported(locustfile):
    state = _make_state(locustfile)
    user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(202, {"order_id": "order-d1", "status": "queued", "duplicate": False}),
                FakeResponse(200, {"order_id": "order-d2", "status": "queued", "duplicate": True}),
                FakeResponse(200, {"order_id": "order-d1", "status": "confirmed"}),
            ]
        )
    )

    outcome = locustfile._execute_duplicate_purchase(user, state, 1)

    assert outcome == "confirmed"
    assert state.counters["orders_created"] == 1
    assert state.counters["duplicate_replays_verified"] == 0
    assert state.counters["duplicate_replay_failures"] == 1
    assert state.counters["invalid_responses"] == 0


def test_status_polling_scenario_bounded_duration_and_terminal_accounting(locustfile):
    timeout_state = _make_state(locustfile, status_poll_duration=0.01, poll_interval=0.001)
    timeout_user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(202, {"order_id": "order-s1", "status": "queued", "duplicate": False}),
                *[
                    FakeResponse(200, {"order_id": "order-s1", "status": "queued"})
                    for _ in range(20)
                ],
            ]
        )
    )
    assert locustfile._execute_status_polling(timeout_user, timeout_state, 1) == "poll_timeout"
    assert timeout_state.counters["poll_timeouts"] == 1
    assert timeout_state.counters["status_sessions_terminal"] == 0
    assert list(timeout_state.expected_order_ids) == ["order-s1"]

    terminal_state = _make_state(locustfile, status_poll_duration=0.01, poll_interval=0.001)
    terminal_user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(202, {"order_id": "order-s2", "status": "queued", "duplicate": False}),
                *[
                    FakeResponse(200, {"order_id": "order-s2", "status": "confirmed"})
                    for _ in range(20)
                ],
            ]
        )
    )
    assert locustfile._execute_status_polling(terminal_user, terminal_state, 2) == "confirmed"
    assert terminal_state.counters["status_sessions_terminal"] == 1
    assert terminal_state.counters["poll_timeouts"] == 0


def test_status_polling_scenario_reports_unexpected_status_response(locustfile):
    state = _make_state(locustfile, status_poll_duration=0.01)
    user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(202, {"order_id": "order-s3", "status": "queued", "duplicate": False}),
                FakeResponse(500, {"error": "server_error"}),
            ]
        )
    )

    assert locustfile._execute_status_polling(user, state, 1) == "poll_failed"
    assert state.counters["status_poll_failures"] == 1
    assert state.counters["unexpected_5xx_responses"] == 1


def test_poll_delay_backoff_and_jitter_bounds(locustfile, monkeypatch):
    fixed = _make_state(locustfile, poll_strategy="fixed", poll_interval=0.125)
    assert locustfile._poll_delay(fixed.config, 0) == 0.125
    none = _make_state(locustfile, poll_strategy="none")
    assert locustfile._poll_delay(none.config, 0) == 0.0

    backoff = _make_state(locustfile, poll_strategy="backoff")
    monkeypatch.setattr(locustfile.random, "uniform", lambda low, high: 1.0)
    assert [locustfile._poll_delay(backoff.config, i) for i in range(6)] == [
        0.5,
        1.0,
        2.0,
        4.0,
        4.0,
        4.0,
    ]
    monkeypatch.setattr(locustfile.random, "uniform", lambda low, high: 0.8)
    assert locustfile._poll_delay(backoff.config, 0) == pytest.approx(0.4)
    monkeypatch.setattr(locustfile.random, "uniform", lambda low, high: 1.2)
    assert locustfile._poll_delay(backoff.config, 1) == pytest.approx(1.2)


def test_poll_until_terminal_uses_exponential_backoff_sequence(locustfile, monkeypatch):
    state = _make_state(locustfile, poll_strategy="backoff", poll_timeout=60.0)
    responses = [
        FakeResponse(200, {"order_id": "order-b", "status": "queued"}) for _ in range(5)
    ]
    responses.append(FakeResponse(200, {"order_id": "order-b", "status": "confirmed"}))
    user = SimpleNamespace(client=FakeClient(responses))
    sleeps: list[float] = []
    monkeypatch.setattr(locustfile.gevent, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(locustfile.random, "uniform", lambda low, high: 1.0)

    assert (
        locustfile._poll_until_terminal(user, state, "order-b", "customer-b") == "confirmed"
    )
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 4.0]


def test_submit_only_unique_purchase_skips_status_polling(locustfile):
    state = _make_state(locustfile, poll_strategy="none")
    response = FakeResponse(
        202, {"order_id": "order-submit", "status": "queued", "duplicate": False}
    )
    user = SimpleNamespace(client=FakeClient([response]))

    outcome = locustfile._execute_unique_purchase(user, state, 1)

    assert outcome == "submitted"
    assert state.counters["orders_created"] == 1
    assert state.counters["poll_timeouts"] == 0
    assert list(state.expected_order_ids) == ["order-submit"]
    assert len(user.client.calls) == 1
    assert user.client.calls[0][0] == "POST"


def test_ambiguous_recovery_retries_same_key_and_payload_after_timeout(locustfile):
    state = _make_state(
        locustfile, scenario="recovery", recovery_retry_interval=0.0
    )
    timeout_response = FakeResponse(
        0,
        None,
        error=locustfile.requests.exceptions.Timeout("read timed out"),
    )
    recovery_response = FakeResponse(
        200, {"order_id": "order-r1", "status": "queued", "duplicate": True}
    )
    poll_response = FakeResponse(
        200, {"order_id": "order-r1", "status": "confirmed"}
    )
    user = SimpleNamespace(
        client=FakeClient([timeout_response, recovery_response, poll_response])
    )

    outcome = locustfile._execute_ambiguous_recovery(user, state, 1)

    assert outcome == "confirmed"
    assert timeout_response.failures, "initial client failure must be preserved"
    assert recovery_response.success_calls == 1
    assert poll_response.success_calls == 1
    post_calls = user.client.calls[:2]
    assert len(post_calls) == 2
    assert post_calls[0][0] == post_calls[1][0] == "POST"
    assert post_calls[0][2]["json"] == post_calls[1][2]["json"]
    assert (
        post_calls[0][2]["headers"]["Idempotency-Key"]
        == post_calls[1][2]["headers"]["Idempotency-Key"]
    )
    assert state.counters["orders_created"] == 0
    assert state.counters["duplicate_replays_verified"] == 0
    assert state.counters["initial_timeout_failures"] == 1
    assert state.counters["initial_ambiguous_503_responses"] == 0
    assert state.counters["ambiguous_http_requests"] == 1
    assert state.counters["recovery_retry_requests"] == 1
    assert state.counters["successful_duplicate_recoveries"] == 1
    assert state.counters["recovered_orders"] == 1
    assert state.counters["recovered_ambiguous_http_failures"] == 1
    assert state.counters["unrecovered_failures"] == 0
    assert state.counters["recovery_failures"] == 0
    assert state.counters["post_failures"] == 0
    assert list(state.expected_order_ids) == ["order-r1"]


def test_ambiguous_recovery_retries_503_and_timeout_with_same_key(locustfile):
    state = _make_state(
        locustfile, scenario="recovery", recovery_retry_interval=0.0
    )
    ambiguous_503 = FakeResponse(503, {"error": "service_unavailable"})
    retry_timeout = FakeResponse(
        0,
        None,
        error=locustfile.requests.exceptions.ConnectionError("connection closed"),
    )
    recovery_response = FakeResponse(
        200, {"order_id": "order-r2", "status": "queued", "duplicate": True}
    )
    poll_response = FakeResponse(
        200, {"order_id": "order-r2", "status": "rejected_out_of_stock"}
    )
    user = SimpleNamespace(
        client=FakeClient(
            [ambiguous_503, retry_timeout, recovery_response, poll_response]
        )
    )

    outcome = locustfile._execute_ambiguous_recovery(user, state, 2)

    assert outcome == "rejected_out_of_stock"
    post_calls = user.client.calls[:3]
    assert len(post_calls) == 3
    assert post_calls[0][2]["json"] == post_calls[1][2]["json"] == post_calls[2][2]["json"]
    assert (
        post_calls[0][2]["headers"]["Idempotency-Key"]
        == post_calls[1][2]["headers"]["Idempotency-Key"]
        == post_calls[2][2]["headers"]["Idempotency-Key"]
    )
    assert ambiguous_503.failures
    assert retry_timeout.failures
    assert state.counters["initial_ambiguous_503_responses"] == 1
    assert state.counters["initial_timeout_failures"] == 0
    assert state.counters["retry_transport_failures"] == 1
    assert state.counters["ambiguous_http_requests"] == 2
    assert state.counters["recovery_retry_requests"] == 2
    assert state.counters["successful_duplicate_recoveries"] == 1
    assert state.counters["recovered_ambiguous_http_failures"] == 2
    assert state.counters["unrecovered_failures"] == 0
    assert list(state.expected_order_ids) == ["order-r2"]


def test_ambiguous_recovery_exhausted_retries_remain_unrecovered_failures(locustfile):
    state = _make_state(
        locustfile,
        scenario="recovery",
        recovery_retries=2,
        recovery_retry_interval=0.0,
    )
    timeouts = [
        FakeResponse(
            0,
            None,
            error=locustfile.requests.exceptions.Timeout("timed out"),
        )
        for _ in range(3)
    ]
    user = SimpleNamespace(client=FakeClient(timeouts))

    outcome = locustfile._execute_ambiguous_recovery(user, state, 1)

    assert outcome == "unrecovered_failure"
    assert all(response.failures for response in timeouts)
    post_calls = user.client.calls
    assert len(post_calls) == 3
    assert post_calls[0][2]["json"] == post_calls[1][2]["json"] == post_calls[2][2]["json"]
    assert (
        post_calls[0][2]["headers"]["Idempotency-Key"]
        == post_calls[1][2]["headers"]["Idempotency-Key"]
        == post_calls[2][2]["headers"]["Idempotency-Key"]
    )
    assert state.counters["initial_timeout_failures"] == 1
    assert state.counters["retry_transport_failures"] == 2
    assert state.counters["ambiguous_http_requests"] == 3
    assert state.counters["recovery_retry_requests"] == 2
    assert state.counters["successful_duplicate_recoveries"] == 0
    assert state.counters["recovered_orders"] == 0
    assert state.counters["recovered_ambiguous_http_failures"] == 0
    assert state.counters["unrecovered_failures"] == 1
    assert state.counters["recovery_failures"] == 1
    assert state.counters["post_failures"] == 1
    assert list(state.expected_order_ids) == []


def test_ambiguous_recovery_exhausted_503_not_counted_as_unexpected_5xx(locustfile):
    state = _make_state(
        locustfile,
        scenario="recovery",
        recovery_retries=1,
        recovery_retry_interval=0.0,
    )
    responses = [
        FakeResponse(503, {"error": "service_unavailable"}) for _ in range(2)
    ]
    user = SimpleNamespace(client=FakeClient(responses))

    outcome = locustfile._execute_ambiguous_recovery(user, state, 1)

    assert outcome == "unrecovered_failure"
    assert all(response.failures for response in responses)
    post_calls = user.client.calls
    assert len(post_calls) == 2
    assert (
        post_calls[0][2]["headers"]["Idempotency-Key"]
        == post_calls[1][2]["headers"]["Idempotency-Key"]
    )
    assert state.counters["initial_ambiguous_503_responses"] == 1
    assert state.counters["retry_ambiguous_503_responses"] == 1
    assert state.counters["ambiguous_http_requests"] == 2
    assert state.counters["unrecovered_failures"] == 1
    assert state.counters["post_failures"] == 1
    assert state.counters["unexpected_5xx_responses"] == 0


def test_ambiguous_recovery_non_ambiguous_retry_failure_is_unrecovered(locustfile):
    state = _make_state(
        locustfile, scenario="recovery", recovery_retry_interval=0.0
    )
    timeout = FakeResponse(
        0, None, error=locustfile.requests.exceptions.Timeout("timed out")
    )
    bad_retry = FakeResponse(409, {"error": "idempotency_conflict"})
    user = SimpleNamespace(client=FakeClient([timeout, bad_retry]))

    assert locustfile._execute_ambiguous_recovery(user, state, 1) == "unrecovered_failure"
    assert bad_retry.failures
    assert state.counters["successful_duplicate_recoveries"] == 0
    assert state.counters["unrecovered_failures"] == 1
    assert state.counters["recovery_failures"] == 1
    assert state.counters["post_failures"] == 1


def test_ambiguous_recovery_initial_202_success_skips_recovery(locustfile):
    state = _make_state(locustfile, scenario="recovery")
    user = SimpleNamespace(
        client=FakeClient(
            [
                FakeResponse(
                    202,
                    {"order_id": "order-r3", "status": "queued", "duplicate": False},
                ),
                FakeResponse(200, {"order_id": "order-r3", "status": "confirmed"}),
            ]
        )
    )

    assert locustfile._execute_ambiguous_recovery(user, state, 1) == "confirmed"
    assert state.counters["orders_created"] == 1
    assert state.counters["recovery_retry_requests"] == 0
    assert state.counters["successful_duplicate_recoveries"] == 0
    assert list(state.expected_order_ids) == ["order-r3"]


def test_cli_parser_accepts_scenario_aliases_and_verify_wait(locustfile):
    parser = argparse.ArgumentParser()
    locustfile._register_custom_arguments(parser)
    for alias, expected in (
        ("a", "unique"),
        ("b", "duplicate"),
        ("c", "status"),
        ("d", "recovery"),
        ("recovery", "recovery"),
        ("ambiguous-timeout", "recovery"),
        ("duplicate-recovery", "recovery"),
    ):
        parsed = parser.parse_args(["--scenario", alias])
        assert locustfile._normalize_scenario(parsed.scenario) == expected
    parsed = parser.parse_args(["--load-profile", "test1", "--verify-wait", "5"])
    assert parsed.load_profile == "test1"
    assert parsed.verify_wait == 5.0
    assert parser.parse_args([]).load_profile == "smoke"
    focused = parser.parse_args(
        [
            "--load-profile",
            "duplicate-recovery",
            "--poll-strategy",
            "backoff",
            "--recovery-retries",
            "3",
            "--recovery-retry-interval",
            "0.25",
            "--fault-injection",
            "drop_order_response_after_commit",
        ]
    )
    assert focused.load_profile == "duplicate-recovery"
    assert focused.poll_strategy == "backoff"
    assert focused.recovery_retries == 3
    assert focused.recovery_retry_interval == 0.25
    assert focused.fault_injection == "drop_order_response_after_commit"
    assert parser.parse_args([]).fault_injection is None


def test_build_summary_waits_for_unfinished_orders_to_drain(locustfile, monkeypatch):
    environment = FakeEnvironment(
        FakeStats(
            FakeStatsEntry(
                "Aggregated",
                "Total",
                requests=2,
                failures=0,
                avg_ms=1.0,
                median_ms=1.0,
                p95_ms=2.0,
            )
        )
    )
    state = _make_state(locustfile, attempts=1, verify_wait=1.0, poll_interval=0.05)
    state.claim_attempt()
    state.increment("orders_created")
    state.record_order_id("order-w1")
    state.finish_attempt("confirmed")
    state.mark_started()
    state.finished_monotonic = state.started_monotonic + 1.0

    queued_body = _verification_body(
        locustfile,
        ok=False,
        summary={
            "orders_total": 1,
            "orders_terminal": 0,
            "orders_confirmed": 0,
            "orders_rejected_out_of_stock": 0,
            "orders_rejected_price_changed": 0,
            "orders_queued": 1,
        },
    )
    ok_body = _verification_body(locustfile, ok=True)
    responses = [(200, queued_body), (200, ok_body)]
    calls = []

    def fake_verify(state_arg, snapshot):
        calls.append(list(snapshot["expected_order_ids"]))
        return responses.pop(0)

    monkeypatch.setattr(locustfile, "_call_verification", fake_verify)

    summary = locustfile._build_summary(environment, state)

    assert len(calls) == 2
    assert summary["ok"] is True
    assert summary["final_outcomes"]["queued"] == 0
    assert summary["checks"]["inventory_verification_ok"] is True


def test_run_attempts_claims_total_attempts_and_catches_unexpected_errors(locustfile):
    state = _make_state(locustfile, attempts=2)
    user = object.__new__(locustfile.UniquePurchaseUser)
    user.client = FakeClient(
        [
            FakeResponse(202, {"order_id": "order-r1", "status": "queued", "duplicate": False}),
            FakeResponse(200, {"order_id": "order-r1", "status": "confirmed"}),
            FakeResponse(202, {"order_id": "order-r2", "status": "queued", "duplicate": False}),
            RuntimeError("unexpected"),
        ]
    )
    user.environment = SimpleNamespace(flashrush_state=state)

    with pytest.raises(locustfile.StopUser):
        user._run_attempts(locustfile._execute_unique_purchase)

    assert state.attempts_claimed == 2
    assert state.attempts_completed == 2
    assert state.attempts_in_flight == 0
    assert state.outcomes["confirmed"] == 1
    assert state.outcomes["unexpected_error"] == 1
    assert state.counters["unexpected_errors"] == 1

    missing_state_user = object.__new__(locustfile.UniquePurchaseUser)
    missing_state_user.environment = SimpleNamespace()
    with pytest.raises(locustfile.StopUser):
        missing_state_user._run_attempts(locustfile._execute_unique_purchase)


def test_stats_snapshot_sorts_endpoints_and_computes_percentiles(locustfile):
    total = FakeStatsEntry(
        "Aggregated",
        "Total",
        requests=15,
        failures=2,
        avg_ms=12.345,
        median_ms=10.0,
        p95_ms=25.555,
    )
    post_entry = FakeStatsEntry(
        "POST", "POST /sales/{sale_id}/orders", requests=10, failures=1, avg_ms=20, median_ms=18, p95_ms=40
    )
    get_entry = FakeStatsEntry(
        "GET", "GET /orders/{order_id}", requests=5, failures=1, avg_ms=5, median_ms=4, p95_ms=9
    )
    unused_entry = FakeStatsEntry("GET", "unused", requests=0, failures=0)
    environment = FakeEnvironment(
        FakeStats(total, {("POST", "x"): post_entry, ("GET", "y"): get_entry, ("GET", "z"): unused_entry})
    )

    snapshot = locustfile._stats_snapshot(environment)

    assert snapshot == {
        "total_requests": 15,
        "successful_responses": 13,
        "failed_responses": 2,
        "average_latency_ms": 12.35,
        "median_latency_ms": 10.0,
        "p95_latency_ms": 25.55,
        "by_endpoint": [
            {
                "method": "GET",
                "name": "GET /orders/{order_id}",
                "requests": 5,
                "failures": 1,
                "average_latency_ms": 5.0,
                "median_latency_ms": 4.0,
                "p95_latency_ms": 9.0,
            },
            {
                "method": "POST",
                "name": "POST /sales/{sale_id}/orders",
                "requests": 10,
                "failures": 1,
                "average_latency_ms": 20.0,
                "median_latency_ms": 18.0,
                "p95_latency_ms": 40.0,
            },
        ],
    }


def test_build_summary_success_and_failure_timeout_reporting(locustfile, monkeypatch):
    stats = FakeStats(
        FakeStatsEntry(
            "Aggregated",
            "Total",
            requests=8,
            failures=0,
            avg_ms=10.0,
            median_ms=8.0,
            p95_ms=20.0,
        )
    )
    environment = FakeEnvironment(stats)
    state = _make_state(locustfile, attempts=2)
    state.seed_response = {"count": 1}
    for _ in range(2):
        attempt = state.claim_attempt()
        assert attempt is not None
        state.increment("orders_created")
        state.increment("duplicate_replays_verified")
        state.record_order_id(f"order-{attempt}")
        state.finish_attempt("confirmed")
    state.mark_started()
    state.finished_monotonic = state.started_monotonic + 2.0
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (200, _verification_body(locustfile)),
    )

    summary = locustfile._build_summary(environment, state)

    assert summary["ok"] is True
    assert summary["local_harness_only"] is True
    assert "not deployed AWS throughput" in summary["warning"]
    assert summary["duration_seconds"] == 2.0
    assert summary["http"]["throughput_requests_per_second"] == 4.0
    assert all(summary["checks"].values())
    assert summary["http_acceptance"] == {
        "orders_created": 2,
        "expected_order_count": 2,
        "duplicate_replays_verified": 2,
        "post_failures": 0,
        "duplicate_replay_failures": 0,
    }
    assert summary["final_outcomes"]["confirmed"] == 2
    assert summary["final_outcomes"]["queued"] == 0
    assert summary["attempt_outcomes"] == {"confirmed": 2}
    assert summary["verification"]["ok"] is True

    failed_state = _make_state(locustfile, attempts=3)
    attempt = failed_state.claim_attempt()
    assert attempt == 1
    failed_state.increment("orders_created")
    failed_state.record_order_id("order-queued")
    for counter in (
        "post_failures",
        "duplicate_replay_failures",
        "status_poll_failures",
        "poll_timeouts",
        "invalid_responses",
        "unexpected_404_responses",
        "unexpected_5xx_responses",
        "unexpected_errors",
    ):
        failed_state.increment(counter)
    failed_state.claim_attempt()
    failed_state.mark_started()
    failed_state.finished_monotonic = failed_state.started_monotonic + 0.5
    failed_environment = FakeEnvironment(
        FakeStats(
            FakeStatsEntry(
                "Aggregated",
                "Total",
                requests=3,
                failures=1,
                avg_ms=10.0,
                median_ms=9.0,
                p95_ms=30.0,
            )
        )
    )
    failed_verify = _verification_body(
        locustfile,
        ok=False,
        summary={
            "orders_total": 1,
            "orders_terminal": 0,
            "orders_confirmed": 0,
            "orders_rejected_out_of_stock": 0,
            "orders_rejected_price_changed": 0,
            "orders_queued": 1,
        },
    )
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (200, failed_verify),
    )

    failed_summary = locustfile._build_summary(failed_environment, failed_state)

    assert failed_summary["ok"] is False
    assert failed_summary["async_processing"]["unfinished_orders"] == ["order-queued"]
    assert failed_summary["async_processing"]["unfinished_queued_orders"] == ["order-queued"]
    assert failed_summary["async_processing"]["attempts_in_flight"] == 2
    assert failed_summary["final_outcomes"]["queued"] == 1
    for check_name in (
        "all_attempts_claimed",
        "all_attempts_completed",
        "no_in_flight_attempts",
        "no_post_failures",
        "no_duplicate_replay_failures",
        "no_status_poll_failures",
        "no_poll_timeouts",
        "no_invalid_responses",
        "no_unexpected_404_responses",
        "no_unexpected_5xx_responses",
        "no_unexpected_errors",
        "no_http_failed_responses",
        "inventory_verification_ok",
    ):
        assert failed_summary["checks"][check_name] is False, check_name


def test_build_summary_reports_recovered_and_unrecovered_ambiguity(
    locustfile, monkeypatch
):
    recovered_stats = FakeStats(
        FakeStatsEntry(
            "Aggregated",
            "Total",
            requests=3,
            failures=1,
            avg_ms=10.0,
            median_ms=8.0,
            p95_ms=20.0,
        )
    )
    recovered_environment = FakeEnvironment(recovered_stats)
    recovered_state = _make_state(locustfile, scenario="recovery", attempts=1)
    recovered_state.claim_attempt()
    for counter in (
        "ambiguous_http_requests",
        "initial_timeout_failures",
        "recovery_retry_requests",
        "successful_duplicate_recoveries",
        "recovered_orders",
        "recovered_ambiguous_http_failures",
    ):
        recovered_state.increment(counter)
    recovered_state.record_order_id("order-r1")
    recovered_state.finish_attempt("confirmed")
    recovered_state.mark_started()
    recovered_state.finished_monotonic = recovered_state.started_monotonic + 1.0
    recovered_body = _verification_body(
        locustfile,
        summary={
            "orders_total": 1,
            "orders_terminal": 1,
            "orders_confirmed": 1,
            "orders_rejected_out_of_stock": 0,
            "orders_rejected_price_changed": 0,
            "orders_queued": 0,
        },
    )
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (200, recovered_body),
    )

    recovered_summary = locustfile._build_summary(
        recovered_environment, recovered_state
    )

    assert recovered_summary["ok"] is False
    assert recovered_summary["http"]["failed_responses"] == 1
    assert recovered_summary["http_acceptance"] == {
        "orders_created": 0,
        "expected_order_count": 1,
        "duplicate_replays_verified": 0,
        "post_failures": 0,
        "duplicate_replay_failures": 0,
    }
    assert recovered_summary["ambiguous_recovery"] == {
        "initial_ambiguous_requests": 1,
        "initial_timeout_failures": 1,
        "initial_transport_disconnects": 0,
        "initial_ambiguous_503_responses": 0,
        "ambiguous_http_requests": 1,
        "recovery_retry_requests": 1,
        "successful_duplicate_recoveries": 1,
        "recovered_orders": 1,
        "recovered_ambiguous_http_failures": 1,
        "retry_transport_failures": 0,
        "retry_ambiguous_503_responses": 0,
        "unrecovered_failures": 0,
        "recovery_failures": 0,
    }
    assert recovered_summary["final_outcomes"]["server_committed_orders"] == 1
    assert recovered_summary["final_outcomes"]["terminal_orders"] == 1
    assert recovered_summary["attempt_outcomes"] == {"confirmed": 1}
    assert recovered_summary["checks"]["no_http_failed_responses"] is False
    assert recovered_summary["checks"]["no_unrecovered_failures"] is True
    assert recovered_summary["checks"]["no_recovery_failures"] is True
    assert recovered_summary["checks"]["all_ambiguous_requests_recovered"] is True
    assert recovered_summary["checks"]["recovery_counts_consistent"] is True

    unrecovered_stats = FakeStats(
        FakeStatsEntry(
            "Aggregated",
            "Total",
            requests=2,
            failures=2,
            avg_ms=10.0,
            median_ms=8.0,
            p95_ms=20.0,
        )
    )
    unrecovered_environment = FakeEnvironment(unrecovered_stats)
    unrecovered_state = _make_state(locustfile, scenario="recovery", attempts=1)
    unrecovered_state.claim_attempt()
    for counter in (
        "ambiguous_http_requests",
        "initial_timeout_failures",
        "unrecovered_failures",
        "recovery_failures",
        "post_failures",
    ):
        unrecovered_state.increment(counter)
    unrecovered_state.finish_attempt("unrecovered_failure")
    unrecovered_state.mark_started()
    unrecovered_state.finished_monotonic = unrecovered_state.started_monotonic + 0.5
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (200, recovered_body),
    )

    unrecovered_summary = locustfile._build_summary(
        unrecovered_environment, unrecovered_state
    )

    assert unrecovered_summary["verification"]["ok"] is True
    assert unrecovered_summary["ok"] is False
    assert unrecovered_summary["http_acceptance"]["orders_created"] == 0
    assert unrecovered_summary["ambiguous_recovery"]["unrecovered_failures"] == 1
    assert unrecovered_summary["final_outcomes"]["server_committed_orders"] == 1
    assert unrecovered_summary["checks"]["no_unrecovered_failures"] is False
    assert unrecovered_summary["checks"]["all_ambiguous_requests_recovered"] is False
    assert unrecovered_summary["checks"]["no_post_failures"] is False
    assert unrecovered_summary["checks"]["no_http_failed_responses"] is False


def test_finalize_and_quitting_exit_code_and_summary_json(locustfile, monkeypatch, tmp_path, capsys):
    summary_path = tmp_path / "summary.json"
    state = _make_state(
        locustfile,
        attempts=1,
        summary_json=str(summary_path),
    )
    state.claim_attempt()
    state.increment("orders_created")
    state.record_order_id("order-f1")
    state.finish_attempt("confirmed")
    state.mark_started()
    state.finished_monotonic = state.started_monotonic + 0.5
    environment = FakeEnvironment(
        FakeStats(
            FakeStatsEntry(
                "Aggregated",
                "Total",
                requests=2,
                failures=0,
                avg_ms=5.0,
                median_ms=5.0,
                p95_ms=6.0,
            )
        )
    )
    environment.flashrush_state = state
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (200, _verification_body(locustfile, summary={
            "orders_total": 1,
            "orders_terminal": 1,
            "orders_confirmed": 1,
            "orders_rejected_out_of_stock": 0,
            "orders_rejected_price_changed": 0,
            "orders_queued": 0,
        })),
    )

    locustfile._on_quitting(environment)
    output = capsys.readouterr().out
    assert "FlashRush local load-test summary (local Moto harness, NOT AWS throughput)" in output
    assert "HTTP acceptance:" in output
    assert "Async processing:" in output
    assert "Final outcomes (verified DB):" in output
    assert "Verification: PASS" in output
    assert "Overall: PASS" in output
    assert environment.process_exit_code is None
    assert state.finalized is True
    written = json.loads(summary_path.read_text(encoding="utf-8"))
    assert written["ok"] is True
    assert state.summary["checks"]["summary_json_written"] is True

    failed_state = _make_state(locustfile, attempts=1)
    failed_state.claim_attempt()
    failed_state.increment("poll_timeouts")
    failed_state.increment("post_failures")
    failed_state.mark_started()
    failed_state.finished_monotonic = failed_state.started_monotonic + 0.1
    failed_environment = FakeEnvironment(
        FakeStats(FakeStatsEntry("Aggregated", "Total", requests=1, failures=1))
    )
    failed_environment.flashrush_state = failed_state
    failed_environment.process_exit_code = None
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (
            200,
            _verification_body(
                locustfile,
                ok=False,
                summary={
                    "orders_total": 1,
                    "orders_terminal": 0,
                    "orders_confirmed": 0,
                    "orders_rejected_out_of_stock": 0,
                    "orders_rejected_price_changed": 0,
                    "orders_queued": 1,
                },
            ),
        ),
    )

    locustfile._on_quitting(failed_environment)
    failed_output = capsys.readouterr().out
    assert "Overall: FAIL" in failed_output
    assert "FAILED CHECK: no_poll_timeouts" in failed_output
    assert "FAILED CHECK: inventory_verification_ok" in failed_output
    assert failed_environment.process_exit_code == 1

    no_state_environment = FakeEnvironment(FakeStats(FakeStatsEntry("Aggregated", "Total")))
    no_state_environment.process_exit_code = None
    locustfile._on_quitting(no_state_environment)
    assert no_state_environment.process_exit_code is None


def test_seed_inventory_and_verification_request_failure_handling(locustfile, monkeypatch):
    class FakeSession:
        def __init__(self, response=None, error=None):
            self.response = response
            self.error = error
            self.closed = False
            self.posts = []
            self.trust_env = True

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            if self.error is not None:
                raise self.error
            return self.response

        def close(self):
            self.closed = True

    class FakeHTTPResponse:
        def __init__(self, status_code, body=None, text=""):
            self.status_code = status_code
            self._body = body
            self.text = text

        def json(self):
            if self._body is None:
                raise ValueError("not json")
            return self._body

    config = _make_config(locustfile, sale_id="sale-seed")

    success_session = FakeSession(
        FakeHTTPResponse(201, {"count": 1, "items": [{"sku": "SKU-1"}]})
    )
    monkeypatch.setattr(locustfile.requests, "Session", lambda: success_session)
    assert locustfile._seed_inventory(config) == {"count": 1, "items": [{"sku": "SKU-1"}]}
    assert success_session.closed is True
    assert success_session.trust_env is False
    assert success_session.posts[0][0] == "http://127.0.0.1:8000/_local/inventory"
    assert success_session.posts[0][1]["json"]["sale_id"] == "sale-seed"

    conflict_session = FakeSession(
        FakeHTTPResponse(409, {"error": "inventory_already_exists"})
    )
    monkeypatch.setattr(locustfile.requests, "Session", lambda: conflict_session)
    with pytest.raises(SystemExit) as exc_info:
        locustfile._seed_inventory(config)
    assert exc_info.value.code == 2
    assert conflict_session.closed is True

    unreachable_session = FakeSession(error=locustfile.requests.ConnectionError("refused"))
    monkeypatch.setattr(locustfile.requests, "Session", lambda: unreachable_session)
    with pytest.raises(SystemExit) as exc_info:
        locustfile._seed_inventory(config)
    assert exc_info.value.code == 2

    verify_fail_session = FakeSession(error=locustfile.requests.Timeout("timed out"))
    monkeypatch.setattr(locustfile.requests, "Session", lambda: verify_fail_session)
    status, body = locustfile._call_verification(
        _make_state(locustfile),
        {
            "expected_order_ids": ["order-1"],
            "counters": {"orders_created": 1},
        },
    )
    assert status is None
    assert body["ok"] is False
    assert body["error"] == "verify_request_failed"
    assert verify_fail_session.closed is True

    invalid_verify_session = FakeSession(FakeHTTPResponse(200, None, text="<html>oops</html>"))
    monkeypatch.setattr(locustfile.requests, "Session", lambda: invalid_verify_session)
    status, body = locustfile._call_verification(
        _make_state(locustfile),
        {
            "expected_order_ids": ["order-1"],
            "counters": {"orders_created": 1},
        },
    )
    assert status == 200
    assert body["ok"] is False
    assert body["error"] == "invalid_verify_response"


def test_arm_fault_injection_success_and_failures(locustfile, monkeypatch):
    class FakeSession:
        def __init__(self, response=None, error=None):
            self.response = response
            self.error = error
            self.posts = []
            self.trust_env = True
            self.closed = False

        def post(self, url, **kwargs):
            self.posts.append((url, kwargs))
            if self.error is not None:
                raise self.error
            return self.response

        def close(self):
            self.closed = True

    class FakeHTTPResponse:
        def __init__(self, status_code, body=None):
            self.status_code = status_code
            self._body = body
            self.text = ""

        def json(self):
            if self._body is None:
                raise ValueError("not json")
            return self._body

    config = _make_config(
        locustfile,
        scenario="recovery",
        attempts=7,
        fault_injection=locustfile.FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT,
    )
    session = FakeSession(
        FakeHTTPResponse(
            200,
            {
                "mode": locustfile.FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT,
                "drop_order_responses_remaining": 7,
                "drop_order_responses_injected": 0,
            },
        )
    )
    monkeypatch.setattr(locustfile.requests, "Session", lambda: session)
    armed = locustfile._arm_fault_injection(config)
    assert armed["drop_order_responses_remaining"] == 7
    assert session.closed is True
    assert session.trust_env is False
    assert session.posts[0][0] == "http://127.0.0.1:8000/_local/faults"
    assert session.posts[0][1]["json"] == {
        "mode": "drop_order_response_after_commit",
        "count": 7,
    }
    assert locustfile._arm_fault_injection(_make_config(locustfile)) == {}

    for response in (
        FakeHTTPResponse(400, {"errors": ["bad"]}),
        FakeHTTPResponse(200, {"mode": "wrong", "drop_order_responses_remaining": 7}),
        FakeHTTPResponse(
            200,
            {
                "mode": locustfile.FAULT_MODE_DROP_ORDER_RESPONSE_AFTER_COMMIT,
                "drop_order_responses_remaining": 6,
            },
        ),
    ):
        bad_session = FakeSession(response)
        monkeypatch.setattr(
            locustfile.requests, "Session", lambda session=bad_session: session
        )
        with pytest.raises(SystemExit) as exc_info:
            locustfile._arm_fault_injection(config)
        assert exc_info.value.code == 2
        assert bad_session.closed is True

    error_session = FakeSession(error=locustfile.requests.ConnectionError("refused"))
    monkeypatch.setattr(locustfile.requests, "Session", lambda: error_session)
    with pytest.raises(SystemExit) as exc_info:
        locustfile._arm_fault_injection(config)
    assert exc_info.value.code == 2
    assert error_session.closed is True


def test_fetch_fault_status_success_and_errors(locustfile, monkeypatch):
    class FakeSession:
        def __init__(self, response=None, error=None):
            self.response = response
            self.error = error
            self.trust_env = True
            self.closed = False

        def get(self, url, **kwargs):
            if self.error is not None:
                raise self.error
            return self.response

        def close(self):
            self.closed = True

    class FakeHTTPResponse:
        def __init__(self, status_code, body=None):
            self.status_code = status_code
            self._body = body
            self.text = ""

        def json(self):
            if self._body is None:
                raise ValueError("not json")
            return self._body

    config = _make_config(locustfile)
    body = {
        "mode": "drop_order_response_after_commit",
        "drop_order_responses_remaining": 0,
        "drop_order_responses_injected": 2,
    }
    session = FakeSession(FakeHTTPResponse(200, body))
    monkeypatch.setattr(locustfile.requests, "Session", lambda: session)

    result = locustfile._fetch_fault_status(config)

    assert result == {"ok": True, "http_status": 200, "body": body}
    assert session.closed is True
    assert session.trust_env is False

    bad_json_session = FakeSession(FakeHTTPResponse(200, None))
    monkeypatch.setattr(
        locustfile.requests, "Session", lambda: bad_json_session
    )
    bad_json = locustfile._fetch_fault_status(config)
    assert bad_json["ok"] is False
    assert bad_json["http_status"] == 200
    assert "raw" in bad_json["body"]

    error_session = FakeSession(error=locustfile.requests.ConnectionError("refused"))
    monkeypatch.setattr(locustfile.requests, "Session", lambda: error_session)
    failed = locustfile._fetch_fault_status(config)
    assert failed["ok"] is False
    assert failed["http_status"] is None
    assert "refused" in failed["error"]


def test_build_summary_requires_armed_fault_injection_to_be_exercised(
    locustfile, monkeypatch
):
    stats = FakeStats(
        FakeStatsEntry(
            "Aggregated",
            "Total",
            requests=3,
            failures=1,
            avg_ms=10.0,
            median_ms=8.0,
            p95_ms=20.0,
        )
    )
    environment = FakeEnvironment(stats)
    state = _make_state(
        locustfile,
        scenario="recovery",
        attempts=1,
        fault_injection="drop_order_response_after_commit",
    )
    state.claim_attempt()
    for counter in (
        "ambiguous_http_requests",
        "initial_timeout_failures",
        "recovery_retry_requests",
        "successful_duplicate_recoveries",
        "recovered_orders",
        "recovered_ambiguous_http_failures",
    ):
        state.increment(counter)
    state.record_order_id("order-r1")
    state.finish_attempt("confirmed")
    state.mark_started()
    state.finished_monotonic = state.started_monotonic + 1.0
    body = _verification_body(
        locustfile,
        summary={
            "orders_total": 1,
            "orders_terminal": 1,
            "orders_confirmed": 1,
            "orders_rejected_out_of_stock": 0,
            "orders_rejected_price_changed": 0,
            "orders_queued": 0,
        },
    )
    monkeypatch.setattr(
        locustfile,
        "_call_verification",
        lambda state_arg, snapshot: (200, body),
    )

    fault_body = {
        "mode": "drop_order_response_after_commit",
        "drop_order_responses_remaining": 0,
        "drop_order_responses_injected": 1,
    }
    monkeypatch.setattr(
        locustfile,
        "_fetch_fault_status",
        lambda config: {"ok": True, "http_status": 200, "body": fault_body},
    )
    exercised = locustfile._build_summary(environment, state)
    assert exercised["checks"]["fault_injection_exercised"] is True
    assert exercised["fault_injection_status"]["body"] == fault_body

    monkeypatch.setattr(
        locustfile,
        "_fetch_fault_status",
        lambda config: {
            "ok": True,
            "http_status": 200,
            "body": {**fault_body, "drop_order_responses_injected": 0},
        },
    )
    not_injected = locustfile._build_summary(environment, state)
    assert not_injected["checks"]["fault_injection_exercised"] is False
    assert not_injected["ok"] is False

    monkeypatch.setattr(
        locustfile,
        "_fetch_fault_status",
        lambda config: {"ok": False, "http_status": None, "error": "unavailable"},
    )
    status_unavailable = locustfile._build_summary(environment, state)
    assert status_unavailable["checks"]["fault_injection_exercised"] is False


def test_call_verification_expects_accepted_plus_recovered_orders(locustfile, monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"ok": True, "summary": {"orders_total": 1}}

    class FakeSession:
        trust_env = True
        closed = False

        def post(self, url, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs["json"]
            return FakeResponse()

        def close(self):
            self.closed = True

    monkeypatch.setattr(locustfile.requests, "Session", FakeSession)
    state = _make_state(locustfile, scenario="recovery")

    status, body = locustfile._call_verification(
        state,
        {
            "expected_order_ids": ["order-r1"],
            "counters": {"orders_created": 0, "recovered_orders": 1},
        },
    )

    assert status == 200 and body["ok"] is True
    assert captured["json"]["expected_order_ids"] == ["order-r1"]
    assert captured["json"]["expected_order_count"] == 1


def test_init_seeds_inventory_selects_class_and_registers_state(locustfile, monkeypatch):
    options = _make_options(locustfile, scenario="c", run_id="run-init", host="http://127.0.0.1:8123")
    environment = SimpleNamespace(host=None, parsed_options=options, user_classes=[])
    monkeypatch.setattr(
        locustfile,
        "_seed_inventory",
        lambda config: {"count": 1, "sale_id": config.sale_id},
    )

    locustfile._on_init(environment, runner=object())

    assert environment.user_classes == [locustfile.OrderStatusPollUser]
    assert locustfile.OrderStatusPollUser.host == "http://127.0.0.1:8123"
    state = environment.flashrush_state
    assert isinstance(state, locustfile.LoadTestState)
    assert state.config.scenario == "status"
    assert state.config.run_id == "run-init"
    assert state.config.sale_id == "sale-run-init"
    assert state.config.attempts == 100
    assert state.seed_response == {"count": 1, "sale_id": "sale-run-init"}

    no_options_environment = SimpleNamespace(host=None, user_classes=[])
    locustfile._on_init(no_options_environment, runner=object())
    assert not hasattr(no_options_environment, "flashrush_state")


def test_init_arms_fault_injection_for_duplicate_recovery_profile(
    locustfile, monkeypatch
):
    options = _make_options(
        locustfile,
        load_profile="duplicate-recovery",
        run_id="run-recovery",
        host="http://127.0.0.1:8123",
    )
    environment = SimpleNamespace(host=None, parsed_options=options, user_classes=[])
    monkeypatch.setattr(
        locustfile,
        "_seed_inventory",
        lambda config: {"count": 1, "sale_id": config.sale_id},
    )
    armed = {
        "mode": "drop_order_response_after_commit",
        "drop_order_responses_remaining": 100,
        "drop_order_responses_injected": 0,
    }
    monkeypatch.setattr(locustfile, "_arm_fault_injection", lambda config: armed)

    locustfile._on_init(environment, runner=object())

    assert environment.user_classes == [locustfile.AmbiguousTimeoutRecoveryUser]
    assert locustfile.AmbiguousTimeoutRecoveryUser.host == "http://127.0.0.1:8123"
    state = environment.flashrush_state
    assert state.config.scenario == "recovery"
    assert state.config.poll_strategy == "backoff"
    assert state.config.fault_injection == "drop_order_response_after_commit"
    assert state.fault_injection_response == armed


def test_coordinator_waits_for_drained_attempts_and_quits(locustfile, monkeypatch):
    state = _make_state(locustfile, attempts=1)
    quit_calls = []

    class FakeRunner:
        def quit(self):
            quit_calls.append(True)

    environment = SimpleNamespace(runner=FakeRunner())

    def fake_sleep(seconds):
        assert seconds > 0
        attempt = state.claim_attempt()
        if attempt is not None:
            state.finish_attempt("confirmed")

    monkeypatch.setattr(locustfile.gevent, "sleep", fake_sleep)
    locustfile._coordinator(environment, state)

    assert quit_calls == [True]
    assert state.finished_monotonic is not None


def test_coordinator_aborts_when_no_progress(locustfile, monkeypatch):
    state = _make_state(locustfile, attempts=1)
    quit_calls = []

    class FakeRunner:
        def quit(self):
            quit_calls.append(True)

    environment = SimpleNamespace(runner=FakeRunner())
    monkeypatch.setattr(locustfile, "_coordinator_stall_timeout", lambda config: 0.0)
    monkeypatch.setattr(locustfile.gevent, "sleep", lambda seconds: None)

    locustfile._coordinator(environment, state)

    assert quit_calls == [True]
    assert state.coordinator_stalled is True
    assert state.finished_monotonic is not None


def test_coordinator_stall_timeout_covers_recovery_retries(locustfile):
    recovery_config = _make_config(
        locustfile,
        scenario="recovery",
        poll_timeout=10.0,
        request_timeout=5.0,
        recovery_retries=3,
        recovery_retry_interval=0.5,
        status_poll_duration=1.0,
    )
    assert locustfile._coordinator_stall_timeout(recovery_config) == (
        10.0 + (5.0 * 5.0) + (4.0 * 0.5) + 15.0
    )


def test_coordinator_stall_timeout_covers_worst_case_attempts(locustfile):
    duplicate_config = _make_config(
        locustfile,
        poll_timeout=40.0,
        request_timeout=20.0,
        status_poll_duration=5.0,
    )
    assert (
        locustfile._coordinator_stall_timeout(duplicate_config)
        == 40.0 + (3.0 * 20.0) + 15.0
    )

    status_config = _make_config(
        locustfile,
        poll_timeout=5.0,
        request_timeout=20.0,
        status_poll_duration=100.0,
    )
    assert (
        locustfile._coordinator_stall_timeout(status_config)
        == 100.0 + (2.0 * 20.0) + 15.0
    )

    tiny_config = _make_config(
        locustfile,
        poll_timeout=0.05,
        request_timeout=1.0,
        status_poll_duration=0.01,
    )
    assert locustfile._coordinator_stall_timeout(tiny_config) == 30.0


def test_event_listener_guards_without_state(locustfile):
    environment = SimpleNamespace(host=None, stats=None, process_exit_code=None)
    locustfile._on_test_start(environment)
    assert not hasattr(environment, "flashrush_state")
