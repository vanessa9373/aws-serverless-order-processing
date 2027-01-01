"""CloudWatch Embedded Metric Format (EMF) business metrics.

Handlers emit one-line JSON EMF events to stdout. Lambda forwards stdout to
CloudWatch Logs, which extracts the embedded metrics into the configured
namespace without any additional IAM permissions.

Every metric uses only bounded, non-identifying dimensions:

- ``Environment`` (deployment environment, e.g. ``dev``/``production``)
- optional ``Outcome`` (a fixed vocabulary: ``out_of_stock`` or ``price_changed``)

Order IDs, sale IDs, customer subjects, email addresses, and other customer
information are never emitted as metric dimensions or EMF properties.
"""
from __future__ import annotations

import json
import math
import re
import sys
import time

from common.config import environment_name, metrics_namespace

DEFAULT_METRICS_NAMESPACE = "FlashRush/Business"
DEFAULT_ENVIRONMENT = "dev"

METRIC_ORDERS_SUBMITTED = "OrdersSubmitted"
METRIC_ORDERS_CONFIRMED = "OrdersConfirmed"
METRIC_ORDER_REJECTIONS = "OrderRejections"
METRIC_IDEMPOTENCY_CONFLICTS = "IdempotencyConflicts"
METRIC_DUPLICATE_ORDER_REPLAYS = "DuplicateOrderReplays"

OUTCOME_OUT_OF_STOCK = "out_of_stock"
OUTCOME_PRICE_CHANGED = "price_changed"
ALLOWED_OUTCOMES = frozenset({OUTCOME_OUT_OF_STOCK, OUTCOME_PRICE_CHANGED})

_METRIC_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
_UNIT_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")


def emit_business_metric(
    name: str,
    value: int | float = 1,
    *,
    outcome: str | None = None,
    unit: str = "Count",
) -> None:
    """Write one EMF metric event to stdout.

    ``outcome`` adds the optional ``Outcome`` dimension. Its value must be in
    the fixed ``ALLOWED_OUTCOMES`` set so arbitrary caller data cannot
    accidentally become a high-cardinality dimension.
    """
    if not isinstance(name, str) or not _METRIC_NAME_PATTERN.fullmatch(name):
        raise ValueError("metric name must be a bounded identifier")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("metric value must be a number")
    if not math.isfinite(float(value)):
        raise ValueError("metric value must be finite")
    if not isinstance(unit, str) or not _UNIT_PATTERN.fullmatch(unit):
        raise ValueError("metric unit must be a bounded identifier")
    if outcome is not None and outcome not in ALLOWED_OUTCOMES:
        raise ValueError(
            "outcome must be one of: " + ", ".join(sorted(ALLOWED_OUTCOMES))
        )

    namespace = metrics_namespace().strip() or DEFAULT_METRICS_NAMESPACE
    environment = environment_name().strip() or DEFAULT_ENVIRONMENT

    dimensions: dict[str, str] = {"Environment": environment}
    dimension_keys = ["Environment"]
    if outcome is not None:
        dimensions["Outcome"] = outcome
        dimension_keys.append("Outcome")

    timestamp_ms = int(time.time() * 1000)
    payload: dict[str, object] = {
        "_aws": {
            "Timestamp": timestamp_ms,
            "CloudWatchMetrics": [
                {
                    "Namespace": namespace,
                    "Dimensions": [dimension_keys],
                    "Metrics": [{"Name": name, "Unit": unit}],
                }
            ],
        },
        **dimensions,
        name: value,
    }
    sys.stdout.write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")
    sys.stdout.flush()
