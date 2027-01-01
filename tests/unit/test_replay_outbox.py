"""Unit tests for scripts/replay_outbox.py recovery behavior."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPLAY_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "replay_outbox.py"


@pytest.fixture(scope="module")
def replay_outbox():
    spec = importlib.util.spec_from_file_location("replay_outbox", REPLAY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _StaticScanTable:
    def __init__(self, items: list):
        self.items = items
        self.calls: list[dict] = []

    def scan(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {"Items": list(self.items)}


def test_find_pending_records_paginates_and_filters_age_and_validity(replay_outbox):
    class PagedTable:
        def __init__(self):
            self.calls = []
            self.pages = [
                {
                    "Items": [
                        {"outbox_id": "old-1", "created_at": 500, "payload": "secret"},
                        {"outbox_id": "too-new", "created_at": 900},
                    ],
                    "LastEvaluatedKey": {"outbox_id": "old-1"},
                },
                {
                    "Items": [
                        {"outbox_id": "old-2", "created_at": 100},
                        {"outbox_id": "bad-age", "created_at": "not-a-number"},
                        {"outbox_id": "", "created_at": 100},
                        {"outbox_id": "negative-age", "created_at": -500},
                        "not-a-dict",
                    ]
                },
            ]

        def scan(self, **kwargs):
            self.calls.append(dict(kwargs))
            return self.pages.pop(0)

    table = PagedTable()
    eligible, summary = replay_outbox.find_pending_records(
        table, min_age_seconds=300, now=1000
    )

    assert eligible == [
        {"outbox_id": "old-1", "created_at": 500, "age_seconds": 500},
        {"outbox_id": "old-2", "created_at": 100, "age_seconds": 900},
    ]
    assert summary == {
        "pending_seen": 6,
        "eligible": 2,
        "skipped_too_new": 1,
        "skipped_invalid_age": 2,
        "skipped_invalid_id": 2,
    }
    assert "payload" not in eligible[0]
    assert len(table.calls) == 2
    assert table.calls[0]["ExpressionAttributeValues"] == {":pending": "PENDING"}
    assert table.calls[1]["ExclusiveStartKey"] == {"outbox_id": "old-1"}


@pytest.mark.parametrize("min_age_seconds", [-1, -100])
def test_find_pending_records_rejects_negative_age(replay_outbox, min_age_seconds):
    table = _StaticScanTable([])

    with pytest.raises(ValueError):
        replay_outbox.find_pending_records(
            table, min_age_seconds=min_age_seconds, now=1000
        )


def test_replay_defaults_to_dry_run_and_never_prints_payload_data(
    replay_outbox, monkeypatch
):
    table = _StaticScanTable(
        [
            {
                "outbox_id": "old",
                "created_at": 100,
                "payload": "SECRET_PAYLOAD_CONTENT",
            },
            {
                "outbox_id": "new",
                "created_at": 950,
                "payload": "SECRET_NEW_PAYLOAD",
            },
        ]
    )

    def forbidden_publish(*args, **kwargs):
        raise AssertionError("publish_outbox_record must not run during dry-run")

    monkeypatch.setattr(
        replay_outbox.outbox_publisher, "publish_outbox_record", forbidden_publish
    )
    lines: list[str] = []

    result = replay_outbox.replay_pending_outbox(
        table,
        min_age_seconds=300,
        now=1000,
        reporter=lines.append,
    )

    assert result == {
        "pending_seen": 2,
        "eligible": 1,
        "skipped_too_new": 1,
        "skipped_invalid_age": 0,
        "skipped_invalid_id": 0,
        "mode": "dry-run",
        "would_publish": 1,
        "published": 0,
        "already_published": 0,
        "failed": 0,
    }
    output = "\n".join(lines)
    assert "would_publish outbox_id=old" in output
    assert "SECRET" not in output
    assert table.items[0]["payload"] == "SECRET_PAYLOAD_CONTENT"
    assert table.items[1]["payload"] == "SECRET_NEW_PAYLOAD"


def test_replay_execute_counts_outcomes_and_leaves_failed_record_pending(
    replay_outbox, monkeypatch
):
    items = [
        {"outbox_id": "ok", "created_at": 100, "payload": "SECRET_OK"},
        {"outbox_id": "already", "created_at": 100, "payload": "SECRET_ALREADY"},
        {"outbox_id": "fail", "created_at": 100, "payload": "SECRET_FAIL"},
    ]
    table = _StaticScanTable(items)
    calls = []
    sentinel_sqs = object()

    def fake_publish(outbox_id, **kwargs):
        calls.append((outbox_id, kwargs))
        if outbox_id == "fail":
            raise RuntimeError("SECRET_FAIL must not be printed")
        if outbox_id == "already":
            return "already_published"
        return "published"

    monkeypatch.setattr(
        replay_outbox.outbox_publisher, "publish_outbox_record", fake_publish
    )
    lines: list[str] = []

    result = replay_outbox.replay_pending_outbox(
        table,
        min_age_seconds=300,
        execute=True,
        now=1000,
        sqs_client=sentinel_sqs,
        queue_url="https://sqs.example/orders",
        reporter=lines.append,
    )

    assert result["mode"] == "execute"
    assert result["eligible"] == 3
    assert result["published"] == 1
    assert result["already_published"] == 1
    assert result["failed"] == 1
    assert result["would_publish"] == 0
    assert [call[0] for call in calls] == ["ok", "already", "fail"]
    for _, kwargs in calls:
        assert kwargs["table"] is table
        assert kwargs["sqs_client"] is sentinel_sqs
        assert kwargs["queue_url"] == "https://sqs.example/orders"
    output = "\n".join(lines)
    assert "failed outbox_id=fail error=RuntimeError" in output
    assert "SECRET" not in output
    assert table.items == items


def test_replay_rejects_negative_min_age(replay_outbox):
    table = _StaticScanTable([])

    with pytest.raises(ValueError):
        replay_outbox.replay_pending_outbox(table, min_age_seconds=-1, now=1000)


def test_main_defaults_to_dry_run_without_creating_sqs_client(
    replay_outbox, monkeypatch
):
    table = object()
    recorded = {}

    def fake_replay(table_arg, **kwargs):
        recorded["table"] = table_arg
        recorded.update(kwargs)
        return {"failed": 0}

    monkeypatch.setattr(replay_outbox, "replay_pending_outbox", fake_replay)

    class FakeResource:
        def Table(self, name):
            recorded["table_name"] = name
            return table

    monkeypatch.setattr(
        replay_outbox.boto3, "resource", lambda *args, **kwargs: FakeResource()
    )

    def forbidden_client(*args, **kwargs):
        raise AssertionError("SQS client must not be created for dry-run")

    monkeypatch.setattr(replay_outbox.boto3, "client", forbidden_client)
    monkeypatch.setenv("OUTBOX_TABLE_NAME", "outbox-unit")

    assert replay_outbox.main([]) == 0
    assert recorded == {
        "table": table,
        "table_name": "outbox-unit",
        "min_age_seconds": 300,
        "execute": False,
        "sqs_client": None,
        "queue_url": None,
    }


def test_main_execute_flag_publishes_and_returns_failure_exit_code(
    replay_outbox, monkeypatch
):
    table = object()
    sentinel_sqs = object()
    recorded = {}

    class FakeResource:
        def Table(self, name):
            recorded["table_name"] = name
            return table

    monkeypatch.setattr(
        replay_outbox.boto3, "resource", lambda *args, **kwargs: FakeResource()
    )
    monkeypatch.setattr(
        replay_outbox.boto3,
        "client",
        lambda service, region_name=None: sentinel_sqs,
    )
    monkeypatch.setenv("OUTBOX_TABLE_NAME", "outbox-unit")
    monkeypatch.setenv("ORDER_QUEUE_URL", "https://sqs.example/orders")

    def fake_replay(table_arg, **kwargs):
        recorded["table"] = table_arg
        recorded.update(kwargs)
        return {"failed": 1}

    monkeypatch.setattr(replay_outbox, "replay_pending_outbox", fake_replay)

    assert replay_outbox.main(["--execute", "--min-age-seconds", "60"]) == 1
    assert recorded == {
        "table_name": "outbox-unit",
        "table": table,
        "min_age_seconds": 60,
        "execute": True,
        "sqs_client": sentinel_sqs,
        "queue_url": "https://sqs.example/orders",
    }


@pytest.mark.parametrize("value", ["-1", "not-an-integer"])
def test_main_rejects_invalid_min_age(replay_outbox, value):
    with pytest.raises(SystemExit) as exc_info:
        replay_outbox.main(["--min-age-seconds", value])

    assert exc_info.value.code == 2


def test_main_reports_setup_failure_without_exception_details(
    replay_outbox, monkeypatch, capsys
):
    def failing_resource(*args, **kwargs):
        raise RuntimeError("SECRET_CREDENTIAL_DETAIL")

    monkeypatch.setattr(replay_outbox.boto3, "resource", failing_resource)

    assert replay_outbox.main([]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "replay_outbox failed: RuntimeError"
