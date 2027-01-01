"""Unit tests for CloudWatch EMF business metrics."""
from __future__ import annotations

import json
import math

import pytest

from common import config, metrics

FORBIDDEN_EMF_TOKENS = (
    "order_id",
    "customer_id",
    "sale_id",
    "owner_subject",
    "correlation_id",
    "email",
    "phone",
    "address",
)


def _emf_events(output: str) -> list[dict]:
    events = []
    for line in output.splitlines():
        if not line.strip():
            continue
        parsed = json.loads(line)
        if "_aws" in parsed:
            events.append(parsed)
    return events


def test_emit_business_metric_writes_environment_dimension_and_namespace(
    monkeypatch, capsys
):
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("METRICS_NAMESPACE", "FlashRush/Test")

    metrics.emit_business_metric(metrics.METRIC_ORDERS_SUBMITTED, 1)

    output = capsys.readouterr().out
    assert output.endswith("\n")
    events = _emf_events(output)
    assert len(events) == 1
    event = events[0]
    assert event["Environment"] == "staging"
    assert event["OrdersSubmitted"] == 1
    assert set(event) == {"_aws", "Environment", "OrdersSubmitted"}

    aws = event["_aws"]
    assert isinstance(aws["Timestamp"], int)
    assert [entry["Namespace"] for entry in aws["CloudWatchMetrics"]] == [
        "FlashRush/Test"
    ]
    definition = aws["CloudWatchMetrics"][0]
    assert definition["Dimensions"] == [["Environment"]]
    assert definition["Metrics"] == [{"Name": "OrdersSubmitted", "Unit": "Count"}]


def test_emit_business_metric_adds_bounded_outcome_dimension(monkeypatch, capsys):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("METRICS_NAMESPACE", "FlashRush/Business")

    metrics.emit_business_metric(
        metrics.METRIC_ORDER_REJECTIONS,
        outcome=metrics.OUTCOME_OUT_OF_STOCK,
    )

    event = _emf_events(capsys.readouterr().out)[0]
    assert event["Environment"] == "production"
    assert event["Outcome"] == "out_of_stock"
    assert event["OrderRejections"] == 1
    definition = event["_aws"]["CloudWatchMetrics"][0]
    assert definition["Dimensions"] == [["Environment", "Outcome"]]
    assert definition["Metrics"] == [{"Name": "OrderRejections", "Unit": "Count"}]


def test_metrics_fall_back_to_default_environment_and_namespace(monkeypatch, capsys):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("METRICS_NAMESPACE", raising=False)

    metrics.emit_business_metric("OrdersConfirmed", 2)
    monkeypatch.setenv("ENVIRONMENT", "   ")
    monkeypatch.setenv("METRICS_NAMESPACE", "   ")
    metrics.emit_business_metric("OrdersConfirmed", 2)

    events = _emf_events(capsys.readouterr().out)
    assert len(events) == 2
    for event in events:
        assert event["Environment"] == "dev"
        assert event["OrdersConfirmed"] == 2
        assert event["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "FlashRush/Business"


def test_metrics_contain_no_customer_or_order_identifiers(monkeypatch, capsys):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("METRICS_NAMESPACE", "FlashRush/Business")

    metrics.emit_business_metric(metrics.METRIC_ORDERS_SUBMITTED)
    metrics.emit_business_metric(metrics.METRIC_ORDERS_CONFIRMED)
    metrics.emit_business_metric(
        metrics.METRIC_ORDER_REJECTIONS, outcome=metrics.OUTCOME_PRICE_CHANGED
    )
    metrics.emit_business_metric(metrics.METRIC_IDEMPOTENCY_CONFLICTS)
    metrics.emit_business_metric(metrics.METRIC_DUPLICATE_ORDER_REPLAYS)

    raw = capsys.readouterr().out
    for token in FORBIDDEN_EMF_TOKENS:
        assert token not in raw
    events = _emf_events(raw)
    assert len(events) == 5
    for event in events:
        dimension_keys = set(event) - {
            "_aws",
            "OrdersSubmitted",
            "OrdersConfirmed",
            "OrderRejections",
            "IdempotencyConflicts",
            "DuplicateOrderReplays",
        }
        assert dimension_keys <= {"Environment", "Outcome"}


def test_business_metric_names_and_outcomes_are_bounded_vocabulary():
    assert {
        metrics.METRIC_ORDERS_SUBMITTED,
        metrics.METRIC_ORDERS_CONFIRMED,
        metrics.METRIC_ORDER_REJECTIONS,
        metrics.METRIC_IDEMPOTENCY_CONFLICTS,
        metrics.METRIC_DUPLICATE_ORDER_REPLAYS,
    } == {
        "OrdersSubmitted",
        "OrdersConfirmed",
        "OrderRejections",
        "IdempotencyConflicts",
        "DuplicateOrderReplays",
    }
    assert {
        metrics.OUTCOME_OUT_OF_STOCK,
        metrics.OUTCOME_PRICE_CHANGED,
    } == {"out_of_stock", "price_changed"}


@pytest.mark.parametrize(
    "name",
    ["", "Bad Name", "1Orders", "Orders-Confirmed", "Orders\nConfirmed", "A" * 129],
)
def test_emit_business_metric_rejects_invalid_metric_names(name, capsys):
    with pytest.raises(ValueError):
        metrics.emit_business_metric(name)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "outcome",
    [
        "",
        "arbitrary_value",
        "pending",
        "Out of Stock",
        "1st",
        "out-of-stock",
        "out\nstock",
        "a" * 65,
    ],
)
def test_emit_business_metric_rejects_invalid_outcomes(outcome, capsys):
    with pytest.raises(ValueError):
        metrics.emit_business_metric("OrderRejections", outcome=outcome)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("value", ["1", None, True, False, object()])
def test_emit_business_metric_rejects_non_numeric_values(value, capsys):
    with pytest.raises(TypeError):
        metrics.emit_business_metric("OrdersSubmitted", value)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_emit_business_metric_rejects_non_finite_values(value, capsys):
    with pytest.raises(ValueError):
        metrics.emit_business_metric("OrdersSubmitted", value)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("unit", ["", "Bad Unit", "1Count", "Count-ms", "C" * 65])
def test_emit_business_metric_rejects_invalid_units(unit, capsys):
    with pytest.raises(ValueError):
        metrics.emit_business_metric("OrdersSubmitted", unit=unit)
    assert capsys.readouterr().out == ""


def test_config_environment_and_namespace_accessors(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("METRICS_NAMESPACE", "Custom/Namespace")
    assert config.environment_name() == "production"
    assert config.metrics_namespace() == "Custom/Namespace"

    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("METRICS_NAMESPACE", raising=False)
    assert config.environment_name() == "dev"
    assert config.metrics_namespace() == "FlashRush/Business"
