"""Concurrency/throughput test for the validate_order handler's business
logic, run in-process against a moto-mocked SQS queue.

This is NOT a network load test — it does not exercise API Gateway, cold
starts, Lambda concurrency limits, or network latency. It measures how
the validation + SQS-send code path holds up under concurrent calls,
which is a real (if narrow) signal: if this is slow, the real system
will be slower; it says nothing about how much slower.

For a real network load test, see docs/limitations.md — that would mean
pointing Locust/k6 at a deployed API Gateway endpoint, which requires an
actual deployment (not done in this repo per the cost-safety rules).
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import boto3
from moto import mock_aws

# The handlers/common packages live under src/, which is the Lambda
# deployment zip's root (see infrastructure/terraform/lambda.tf) — not
# this scripts/ directory's parent. Add it explicitly rather than
# relying on being invoked a particular way.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


def _setup_mock_queue() -> str:
    os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
    os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
    os.environ.setdefault("AWS_REGION", "us-east-1")
    sqs = boto3.client("sqs", region_name="us-east-1")
    queue = sqs.create_queue(QueueName="load-test-orders-queue")
    os.environ["ORDER_QUEUE_URL"] = queue["QueueUrl"]
    return queue["QueueUrl"]


def _one_request(i: int) -> float:
    from handlers import validate_order

    payload = {
        "customer_id": f"cust-{i}",
        "items": [{"sku": "SKU-1", "quantity": 1, "unit_price": 9.99}],
        "total": 9.99,
    }
    event = {"headers": {}, "body": json.dumps(payload)}

    start = time.perf_counter()
    response = validate_order.lambda_handler(event, None)
    elapsed_ms = (time.perf_counter() - start) * 1000
    assert response["statusCode"] == 202, response
    return elapsed_ms


def main() -> None:
    parser = argparse.ArgumentParser(description="Concurrency test for validate_order")
    parser.add_argument("--requests", type=int, default=500)
    parser.add_argument("--concurrency", type=int, default=20)
    args = parser.parse_args()

    with mock_aws():
        _setup_mock_queue()
        start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            latencies_ms = list(pool.map(_one_request, range(args.requests)))
        total_elapsed_s = time.perf_counter() - start

    latencies_ms.sort()
    p50 = statistics.median(latencies_ms)
    p95 = latencies_ms[int(len(latencies_ms) * 0.95)]
    throughput = args.requests / total_elapsed_s

    print(f"requests={args.requests} concurrency={args.concurrency}")
    print(f"total_time={total_elapsed_s:.2f}s  throughput={throughput:.1f} req/s")
    print(f"p50={p50:.2f}ms  p95={p95:.2f}ms  max={latencies_ms[-1]:.2f}ms")


if __name__ == "__main__":
    main()
