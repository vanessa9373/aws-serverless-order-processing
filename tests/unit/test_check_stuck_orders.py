"""Unit tests for scripts/check_stuck_orders.py stuck-order detection."""
from __future__ import annotations

import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "check_stuck_orders.py"


@pytest.fixture(scope="module")
def check_stuck_orders():
    spec = importlib.util.spec_from_file_location("check_stuck_orders", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StaticScanTable:
    def __init__(self, items):
        self.items = list(items)
        self.calls = []

    def scan(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {"Items": list(self.items)}


class _FakeSQS:
    def __init__(self, attributes=None):
        self.attributes = attributes or {}
        self.calls = []

    def get_queue_attributes(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {"Attributes": self.attributes}


def test_scan_queued_orders_paginates_filters_age_and_bounds_samples(check_stuck_orders):
    class PagedTable:
        def __init__(self):
            self.calls = []
            self.pages = [
                {
                    "Items": [
                        {"order_id": "old-1", "created_at": 100},
                        {"order_id": "boundary", "created_at": 700},
                        {"order_id": "too-new", "created_at": 900},
                        {"order_id": "bad-age", "created_at": "not-a-number"},
                        {"order_id": "negative-age", "created_at": -5},
                        {"order_id": "", "created_at": 100},
                        {"order_id": "bool-age", "created_at": True},
                        "not-a-dict",
                    ],
                    "LastEvaluatedKey": {"order_id": "old-1"},
                },
                {
                    "Items": [
                        {"order_id": "old-2", "created_at": Decimal("50")},
                    ]
                },
            ]

        def scan(self, **kwargs):
            self.calls.append(dict(kwargs))
            return self.pages.pop(0)

    table = PagedTable()
    result = check_stuck_orders.scan_queued_orders(
        table, stale_after_seconds=300, now=1000, max_samples=2
    )

    assert result["queued_seen"] == 8
    assert result["stale_queued"] == 3
    assert result["skipped_invalid_age"] == 3
    assert result["skipped_invalid_id"] == 1
    assert result["oldest_queued_age_seconds"] == 950
    assert result["samples"] == [
        {"order_id": "old-2", "created_at": 50, "age_seconds": 950},
        {"order_id": "old-1", "created_at": 100, "age_seconds": 900},
    ]

    assert len(table.calls) == 2
    assert table.calls[0]["FilterExpression"] == "#status = :status"
    assert table.calls[0]["ExpressionAttributeValues"] == {":status": "queued"}
    assert table.calls[0]["ProjectionExpression"] == "order_id, created_at"
    assert table.calls[1]["ExclusiveStartKey"] == {"order_id": "old-1"}


def test_scan_pending_outbox_filters_age_and_keeps_only_safe_fields(check_stuck_orders):
    table = _StaticScanTable(
        [
            {
                "outbox_id": "out-old",
                "order_id": "order-old",
                "created_at": 100,
                "payload": "SECRET_CUSTOMER_PAYLOAD",
                "status": "PENDING",
            },
            {
                "outbox_id": "out-new",
                "order_id": "order-new",
                "created_at": 800,
            },
            {
                "outbox_id": "out-no-order",
                "order_id": "",
                "created_at": 600,
            },
            {
                "outbox_id": "",
                "order_id": "order-missing-id",
                "created_at": 100,
            },
        ]
    )

    result = check_stuck_orders.scan_pending_outbox(
        table, stale_after_seconds=300, now=1000
    )

    assert result["pending_seen"] == 4
    assert result["stale_pending"] == 2
    assert result["skipped_invalid_age"] == 0
    assert result["skipped_invalid_id"] == 1
    assert result["oldest_pending_age_seconds"] == 900
    assert result["samples"] == [
        {
            "outbox_id": "out-old",
            "order_id": "order-old",
            "created_at": 100,
            "age_seconds": 900,
        },
        {"outbox_id": "out-no-order", "created_at": 600, "age_seconds": 400},
    ]
    assert "SECRET_CUSTOMER_PAYLOAD" not in str(result)
    assert table.calls[0]["ExpressionAttributeValues"] == {":status": "PENDING"}
    assert table.calls[0]["ProjectionExpression"] == "outbox_id, order_id, created_at"


@pytest.mark.parametrize("seconds", [-1, -300])
def test_scan_thresholds_reject_negative_values(check_stuck_orders, seconds):
    table = _StaticScanTable([])
    with pytest.raises(ValueError):
        check_stuck_orders.scan_queued_orders(
            table, stale_after_seconds=seconds, now=1000
        )
    with pytest.raises(ValueError):
        check_stuck_orders.scan_pending_outbox(
            table, stale_after_seconds=seconds, now=1000
        )


def test_read_dlq_depth_sums_counts_and_tolerates_missing_values(check_stuck_orders):
    sqs = _FakeSQS(
        {
            "ApproximateNumberOfMessages": "2",
            "ApproximateNumberOfMessagesNotVisible": "1",
            "ApproximateNumberOfMessagesDelayed": "bad",
        }
    )
    result = check_stuck_orders.read_dlq_depth(sqs, "https://sqs.example/orders-dlq")

    assert result == {"visible": 2, "not_visible": 1, "delayed": 0, "total": 3}
    assert sqs.calls == [
        {
            "QueueUrl": "https://sqs.example/orders-dlq",
            "AttributeNames": [
                "ApproximateNumberOfMessages",
                "ApproximateNumberOfMessagesNotVisible",
                "ApproximateNumberOfMessagesDelayed",
            ],
        }
    ]
    with pytest.raises(ValueError):
        check_stuck_orders.read_dlq_depth(sqs, "")


def test_check_stuck_orders_collects_findings_without_payload_data(check_stuck_orders):
    orders = _StaticScanTable([{"order_id": "order-old", "created_at": 100}])
    outbox = _StaticScanTable(
        [
            {
                "outbox_id": "out-old",
                "created_at": 500,
                "payload": "SECRET",
            }
        ]
    )
    sqs = _FakeSQS({"ApproximateNumberOfMessages": "1"})

    result = check_stuck_orders.check_stuck_orders(
        orders_table=orders,
        outbox_table=outbox,
        sqs_client=sqs,
        orders_dlq_url="https://sqs.example/orders-dlq",
        queued_stale_after_seconds=300,
        outbox_stale_after_seconds=300,
        environment=" staging ",
        now=1000,
    )

    assert result["environment"] == "staging"
    assert result["checked_at"] == 1000
    assert result["thresholds"] == {
        "queued_orders_stale_after_seconds": 300,
        "pending_outbox_stale_after_seconds": 300,
    }
    assert result["queued_orders"]["stale_queued"] == 1
    assert result["pending_outbox"]["stale_pending"] == 1
    assert result["processing_dlq"]["total"] == 1
    assert result["has_findings"] is True
    assert "SECRET" not in str(result)

    empty = check_stuck_orders.check_stuck_orders(
        orders_table=_StaticScanTable([]),
        outbox_table=_StaticScanTable([]),
        sqs_client=_FakeSQS({}),
        orders_dlq_url="https://sqs.example/orders-dlq",
        queued_stale_after_seconds=300,
        outbox_stale_after_seconds=300,
        environment="dev",
        now=1000,
    )
    assert empty["has_findings"] is False


def test_check_stuck_orders_rejects_blank_environment(check_stuck_orders):
    with pytest.raises(ValueError):
        check_stuck_orders.check_stuck_orders(
            orders_table=_StaticScanTable([]),
            outbox_table=_StaticScanTable([]),
            sqs_client=_FakeSQS({}),
            orders_dlq_url="https://sqs.example/orders-dlq",
            queued_stale_after_seconds=300,
            outbox_stale_after_seconds=300,
            environment=" ",
            now=1000,
        )


def test_build_metric_data_is_count_only_with_environment_dimension(
    check_stuck_orders,
):
    result = {
        "environment": "production",
        "queued_orders": {"stale_queued": 3},
        "pending_outbox": {"pending_seen": 5, "stale_pending": 2},
    }

    payloads = check_stuck_orders.build_metric_data(result)

    assert len(payloads) == 2
    business, operational = payloads
    assert business == {
        "Namespace": "FlashRush/Business",
        "MetricData": [
            {
                "MetricName": "PendingOutboxEvents",
                "Dimensions": [{"Name": "Environment", "Value": "production"}],
                "Value": 5.0,
                "Unit": "Count",
            }
        ],
    }
    assert operational == {
        "Namespace": "FlashRush/Operational",
        "MetricData": [
            {
                "MetricName": "StuckQueuedOrders",
                "Dimensions": [{"Name": "Environment", "Value": "production"}],
                "Value": 3.0,
                "Unit": "Count",
            },
            {
                "MetricName": "StuckPendingOutboxEvents",
                "Dimensions": [{"Name": "Environment", "Value": "production"}],
                "Value": 2.0,
                "Unit": "Count",
            },
        ],
    }
    for payload in payloads:
        for metric in payload["MetricData"]:
            assert set(metric) == {
                "MetricName",
                "Dimensions",
                "Value",
                "Unit",
            }
            assert metric["Dimensions"] == [
                {"Name": "Environment", "Value": "production"}
            ]
    rendered = str(payloads)
    for forbidden in ("order_id", "outbox_id", "sale_id", "customer_id"):
        assert forbidden not in rendered


def test_publish_metrics_calls_put_metric_data_for_each_payload(check_stuck_orders):
    calls = []

    class FakeCloudWatch:
        def put_metric_data(self, **kwargs):
            calls.append(kwargs)

    result = {
        "environment": "dev",
        "queued_orders": {"stale_queued": 0},
        "pending_outbox": {"pending_seen": 1, "stale_pending": 0},
    }
    check_stuck_orders.publish_metrics(FakeCloudWatch(), result)

    assert [call["Namespace"] for call in calls] == [
        "FlashRush/Business",
        "FlashRush/Operational",
    ]


def test_main_is_read_only_by_default_and_resolves_default_names(
    check_stuck_orders, monkeypatch, capsys
):
    recorded = {}
    table = object()

    class FakeDynamoResource:
        def Table(self, name):
            recorded.setdefault("tables", []).append(name)
            return table

    class FakeSQSClient:
        def get_queue_url(self, QueueName):
            recorded["queue_name"] = QueueName
            return {"QueueUrl": "https://sqs.example/orders-dlq"}

    class ForbiddenCloudWatch:
        def put_metric_data(self, **kwargs):
            raise AssertionError("dry-run must not publish CloudWatch metrics")

    monkeypatch.setattr(
        check_stuck_orders.boto3,
        "resource",
        lambda service, region_name=None: FakeDynamoResource(),
    )
    monkeypatch.setattr(
        check_stuck_orders.boto3,
        "client",
        lambda service, region_name=None: FakeSQSClient()
        if service == "sqs"
        else ForbiddenCloudWatch(),
    )

    def fake_check(**kwargs):
        recorded["kwargs"] = kwargs
        return {
            "environment": kwargs["environment"],
            "has_findings": False,
            "queued_orders": {"stale_queued": 0},
            "pending_outbox": {"pending_seen": 0, "stale_pending": 0},
            "processing_dlq": {"total": 0},
            "thresholds": {},
            "checked_at": 1,
        }

    monkeypatch.setattr(check_stuck_orders, "check_stuck_orders", fake_check)

    exit_code = check_stuck_orders.main(
        ["--project-name", "proj", "--environment", "staging"]
    )

    assert exit_code == 0
    assert recorded["tables"] == ["proj-staging-orders", "proj-staging-outbox"]
    assert recorded["queue_name"] == "proj-staging-orders-dlq"
    assert recorded["kwargs"]["environment"] == "staging"
    assert recorded["kwargs"]["queued_stale_after_seconds"] == 900
    assert recorded["kwargs"]["outbox_stale_after_seconds"] == 300
    assert capsys.readouterr().out.strip()


def test_main_publish_metrics_and_fail_on_findings(
    check_stuck_orders, monkeypatch, capsys
):
    published = []

    class FakeCloudWatch:
        def put_metric_data(self, **kwargs):
            published.append(kwargs)

    monkeypatch.setattr(
        check_stuck_orders.boto3,
        "resource",
        lambda service, region_name=None: type(
            "FakeDynamo", (), {"Table": lambda self, name: object()}
        )(),
    )
    monkeypatch.setattr(
        check_stuck_orders.boto3,
        "client",
        lambda service, region_name=None: FakeCloudWatch()
        if service == "cloudwatch"
        else type(
            "FakeSQS", (), {"get_queue_url": lambda self, QueueName: {"QueueUrl": "url"}}
        )(),
    )
    monkeypatch.setattr(
        check_stuck_orders,
        "check_stuck_orders",
        lambda **kwargs: {
            "environment": "dev",
            "has_findings": True,
            "queued_orders": {"stale_queued": 1},
            "pending_outbox": {"pending_seen": 2, "stale_pending": 1},
            "processing_dlq": {"total": 0},
            "thresholds": {},
            "checked_at": 1,
        },
    )

    exit_code = check_stuck_orders.main(
        [
            "--environment",
            "dev",
            "--orders-dlq-url",
            "https://sqs.example/orders-dlq",
            "--publish-metrics",
            "--fail-on-findings",
        ]
    )

    assert exit_code == 1
    assert [payload["Namespace"] for payload in published] == [
        "FlashRush/Business",
        "FlashRush/Operational",
    ]
    assert capsys.readouterr().out.strip()


def test_main_failure_reports_only_exception_type(check_stuck_orders, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise RuntimeError("SECRET_IDENTIFIER_SHOULD_NOT_PRINT")

    monkeypatch.setattr(check_stuck_orders.boto3, "resource", fail)
    monkeypatch.setattr(check_stuck_orders.boto3, "client", fail)

    exit_code = check_stuck_orders.main([])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "RuntimeError" in captured.err
    assert "SECRET_IDENTIFIER_SHOULD_NOT_PRINT" not in captured.err
    assert "SECRET_IDENTIFIER_SHOULD_NOT_PRINT" not in captured.out


def test_main_rejects_negative_threshold(check_stuck_orders):
    with pytest.raises(SystemExit) as exc_info:
        check_stuck_orders.main(["--queued-age-seconds", "-1"])
    assert exc_info.value.code == 2
