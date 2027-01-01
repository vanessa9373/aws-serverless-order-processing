"""Seed inventory in a running local FlashRush harness.

Calls the harness's ``POST /_local/inventory`` control endpoint, which invokes
the real ``handlers.inventory_admin`` trusted ``create_inventory`` path against the
harness's in-process Moto DynamoDB tables. Existing inventory is never reset:
the handler's conditional transaction returns ``409 inventory_already_exists``
and this script exits non-zero.

Usage:
    python scripts/seed_inventory.py --sale-id sale-1 --sku SKU-1 --stock 100 --unit-price 19.99
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
# Never route loopback harness traffic through a system HTTP proxy.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class LocalHarnessClientError(Exception):
    def __init__(self, message: str, *, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def validate_local_base_url(base_url: str) -> str:
    candidate = base_url.strip()
    try:
        parsed = urlsplit(candidate)
        _ = parsed.port
    except ValueError as exc:
        raise LocalHarnessClientError(
            f"base URL is not a valid local harness URL: {base_url!r}", exit_code=2
        ) from exc
    if parsed.scheme != "http":
        raise LocalHarnessClientError(
            f"base URL must use plain http for the local loopback harness: {base_url!r}",
            exit_code=2,
        )
    if parsed.hostname not in LOOPBACK_HOSTS:
        raise LocalHarnessClientError(
            "base URL must target the local loopback harness (http://127.0.0.1 or "
            f"http://localhost); got {base_url!r}",
            exit_code=2,
        )
    if parsed.username is not None or parsed.password is not None:
        raise LocalHarnessClientError(
            "base URL must not include credentials", exit_code=2
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise LocalHarnessClientError(
            "base URL must not include a path, query, or fragment", exit_code=2
        )
    return candidate.rstrip("/")


def request_json(
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    timeout: float = 30.0,
) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            body = json.loads(raw) if raw.strip() else {}
            return int(response.status), body
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            body = {"error": raw.strip()}
        return int(exc.code), body if isinstance(body, dict) else {"body": body}
    except urllib.error.URLError as exc:
        raise LocalHarnessClientError(
            f"Could not reach the local harness at {url}: {exc.reason}. "
            "Start it first with: python scripts/local_api_server.py",
            exit_code=2,
        ) from exc
    except OSError as exc:
        raise LocalHarnessClientError(
            f"Could not communicate with the local harness at {url}: {exc}",
            exit_code=2,
        ) from exc


def seed_inventory(
    base_url: str,
    *,
    sale_id: str,
    sku: str,
    stock: int,
    unit_price: str,
) -> tuple[int, dict]:
    normalized_url = validate_local_base_url(base_url)
    return request_json(
        "POST",
        f"{normalized_url}/_local/inventory",
        {
            "sale_id": sale_id,
            "items": [
                {
                    "sku": sku,
                    "stock": stock,
                    "unit_price": unit_price,
                }
            ],
        },
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Seed one SKU's inventory through the real inventory handler in a "
            "running local FlashRush harness (existing stock is never reset)."
        )
    )
    parser.add_argument("--sale-id", required=True, help="sale identifier")
    parser.add_argument("--sku", required=True, help="SKU identifier")
    parser.add_argument("--stock", required=True, type=int, help="initial stock (> 0)")
    parser.add_argument(
        "--unit-price",
        required=True,
        help="authoritative unit price, for example 19.99",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("FLASHRUSH_LOCAL_URL", DEFAULT_BASE_URL),
        help=(
            "local harness base URL "
            f"(default: $FLASHRUSH_LOCAL_URL or {DEFAULT_BASE_URL})"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        status, body = seed_inventory(
            args.base_url,
            sale_id=args.sale_id,
            sku=args.sku,
            stock=args.stock,
            unit_price=args.unit_price,
        )
    except LocalHarnessClientError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code

    if 200 <= status < 300:
        items = body.get("items") if isinstance(body.get("items"), list) else []
        detail = ", ".join(
            f"{item.get('sku')} stock={item.get('total_stock')} "
            f"price={item.get('unit_price')}"
            for item in items
            if isinstance(item, dict)
        )
        print(f"Seeded inventory for sale {args.sale_id}: {detail or body}")
        return 0

    if status == 409:
        print(
            f"error: inventory already exists for sale {args.sale_id!r}; "
            "refusing to reset existing stock",
            file=sys.stderr,
        )
    else:
        print(f"error: seeding failed with HTTP {status}", file=sys.stderr)
    print(json.dumps(body, indent=2, sort_keys=True), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
