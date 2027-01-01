"""Verify inventory and order invariants in a running local FlashRush harness.

Moto state is process-local to ``scripts/local_api_server.py``, so this script
queries the harness's ``/_local/verify`` control endpoint rather than opening a
separate mock AWS session. The endpoint reads the real Moto DynamoDB tables:
inventory rows, order rows, and idempotency rows.

Checks include non-negative inventory, ``available + reserved == total_stock``,
confirmed order quantities matching reserved quantities (no double
reservation), no duplicate idempotency key producing multiple orders,
all orders terminal (no unfinished queued orders), and optional expected order
IDs reaching terminal states.

Exit codes: 0 = all invariants pass, 1 = verification failed, 2 = harness
unreachable or invalid usage.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

# Keep scripts/ importable when invoked as a file path.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from seed_inventory import (  # noqa: E402
    DEFAULT_BASE_URL,
    LocalHarnessClientError,
    request_json,
    validate_local_base_url,
)


def _collect_expected_order_ids(args) -> list[str]:
    expected: list[str] = []
    for value in args.expected_order_id or []:
        cleaned = value.strip()
        if cleaned:
            expected.append(cleaned)
    if args.expected_orders_file:
        path = Path(args.expected_orders_file)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LocalHarnessClientError(
                f"Could not read expected orders file {path}: {exc}", exit_code=2
            ) from exc
        for line in text.splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#"):
                expected.append(cleaned)
    # Preserve order while removing duplicates.
    return list(dict.fromkeys(expected))


def verify_inventory(
    base_url: str,
    *,
    sale_id: str,
    sku: str | None = None,
    expected_order_ids: list[str] | None = None,
    expected_order_count: int | None = None,
    wait_seconds: float = 0.0,
    poll_interval: float = 0.5,
) -> tuple[int, dict]:
    normalized_url = validate_local_base_url(base_url)
    if expected_order_count is not None and expected_order_count < 0:
        raise LocalHarnessClientError(
            "expected_order_count must be a non-negative integer", exit_code=2
        )
    payload: dict[str, object] = {"sale_id": sale_id}
    if sku:
        payload["sku"] = sku
    if expected_order_ids:
        payload["expected_order_ids"] = expected_order_ids
    if expected_order_count is not None:
        payload["expected_order_count"] = expected_order_count

    deadline = time.monotonic() + max(wait_seconds, 0.0)
    while True:
        status, body = request_json(
            "POST",
            f"{normalized_url}/_local/verify",
            payload,
            timeout=60.0,
        )
        if body.get("ok") or status != 200 or time.monotonic() >= deadline:
            return status, body
        time.sleep(max(poll_interval, 0.05))


def _print_human(body: dict) -> None:
    ok = bool(body.get("ok"))
    sale_id = body.get("sale_id")
    print(f"Sale {sale_id}: {'PASS' if ok else 'FAIL'}")
    if body.get("error") == "inventory_not_found":
        print("  inventory: not found")
    inventory_rows = body.get("inventory")
    if isinstance(inventory_rows, list):
        for row in inventory_rows:
            if not isinstance(row, dict):
                continue
            print(
                f"  inventory {row.get('sku')}: total={row.get('total_stock')} "
                f"available={row.get('available')} reserved={row.get('reserved')} "
                f"unit_price={row.get('unit_price')}"
            )
    summary = body.get("summary")
    if isinstance(summary, dict):
        print(
            "  orders: "
            f"total={summary.get('orders_total')} "
            f"confirmed={summary.get('orders_confirmed')} "
            f"rejected_out_of_stock={summary.get('orders_rejected_out_of_stock')} "
            f"rejected_price_changed={summary.get('orders_rejected_price_changed')} "
            f"queued={summary.get('orders_queued')}"
        )
        print(
            "  confirmed_quantity_by_sku="
            f"{summary.get('confirmed_quantity_by_sku')} "
            "reserved_by_sku="
            f"{summary.get('reserved_by_sku')}"
        )
        if summary.get("expected_order_count") is not None:
            print(f"  expected_order_count={summary.get('expected_order_count')}")
    checks = body.get("checks")
    if isinstance(checks, dict):
        for name, passed in checks.items():
            print(f"  {'PASS' if passed else 'FAIL'} {name}")
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        print("  errors:")
        for message in errors:
            print(f"    - {message}")
    unfinished = body.get("unfinished_queued_orders")
    if isinstance(unfinished, list) and unfinished:
        print(f"  unfinished_queued_orders: {', '.join(str(x) for x in unfinished)}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Verify inventory, order, and idempotency invariants against the "
            "running local FlashRush harness."
        )
    )
    parser.add_argument("--sale-id", required=True, help="sale identifier to verify")
    parser.add_argument("--sku", help="optional SKU that must exist for this sale")
    parser.add_argument(
        "--expected-order-id",
        action="append",
        default=[],
        help="order ID expected to exist and be terminal (repeatable)",
    )
    parser.add_argument(
        "--expected-orders-file",
        help="file with one expected order ID per line",
    )
    parser.add_argument(
        "--expected-order-count",
        type=int,
        help="expected total number of orders stored for this sale",
    )
    parser.add_argument(
        "--wait-seconds",
        type=float,
        default=0.0,
        help="wait up to this many seconds for invariants to pass (default: 0)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help="poll interval while waiting (default: 0.5 seconds)",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("FLASHRUSH_LOCAL_URL", DEFAULT_BASE_URL),
        help=(
            "local harness base URL "
            f"(default: $FLASHRUSH_LOCAL_URL or {DEFAULT_BASE_URL})"
        ),
    )
    parser.add_argument(
        "--json", action="store_true", dest="json_output", help="print full JSON result"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        expected_order_ids = _collect_expected_order_ids(args)
        status, body = verify_inventory(
            args.base_url,
            sale_id=args.sale_id,
            sku=args.sku,
            expected_order_ids=expected_order_ids,
            expected_order_count=args.expected_order_count,
            wait_seconds=args.wait_seconds,
            poll_interval=args.poll_interval,
        )
    except LocalHarnessClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code

    if args.json_output:
        print(json.dumps(body, indent=2, sort_keys=True))
    else:
        _print_human(body)

    if status == 404:
        print(f"error: no inventory found for sale {args.sale_id!r}", file=sys.stderr)
        return 1
    if status != 200:
        print(f"error: verification request failed with HTTP {status}", file=sys.stderr)
        return 1
    return 0 if body.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
