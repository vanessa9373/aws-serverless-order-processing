"""Smoke test for the offline Lambda packaging/import script."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "smoke_lambda_package.py"

EXPECTED_HANDLERS = (
    "handlers.validate_order.lambda_handler",
    "handlers.process_order.lambda_handler",
    "handlers.notify.lambda_handler",
    "handlers.inventory.lambda_handler",
    "handlers.inventory_admin.lambda_handler",
    "handlers.place_order.lambda_handler",
    "handlers.outbox_publisher.lambda_handler",
    "handlers.order_status.lambda_handler",
)


def test_lambda_packaging_smoke_imports_every_configured_handler():
    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "Lambda packaging smoke test passed" in result.stdout
    for handler in EXPECTED_HANDLERS:
        assert f"imported {handler}" in result.stdout
