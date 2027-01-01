#!/usr/bin/env python3
"""Smoke-test the Lambda deployment package shape and handler imports.

Mirrors the Terraform ``archive_file`` data source in
``infrastructure/terraform/lambda.tf``: zip the *contents* of ``src/`` at the
zip root, extract it into a clean directory, then import every configured
``handler = "module.function"`` and assert the function is callable. This runs
fully offline and never calls AWS.
"""
from __future__ import annotations

import importlib
import re
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
LAMBDA_TF = ROOT / "infrastructure" / "terraform" / "lambda.tf"
HANDLER_RE = re.compile(r'^\s*handler\s*=\s*"([^"]+)"', re.MULTILINE)
RUNTIME_RE = re.compile(r'^\s*runtime\s*=\s*"([^"]+)"', re.MULTILINE)


def configured_handlers() -> list[str]:
    """Return Lambda handler paths declared in Terraform."""
    text = LAMBDA_TF.read_text(encoding="utf-8")
    handlers = HANDLER_RE.findall(text)
    if not handlers:
        raise SystemExit(f"No Lambda handlers found in {LAMBDA_TF}")
    runtimes = set(RUNTIME_RE.findall(text))
    if runtimes != {"python3.12"}:
        raise SystemExit(
            f"Expected only python3.12 Lambda runtimes, found {sorted(runtimes)}"
        )
    return handlers


def build_lambda_zip(zip_path: Path) -> int:
    """Create a zip with ``src/`` contents at the archive root."""
    file_count = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(SRC_DIR.rglob("*")):
            if (
                not path.is_file()
                or "__pycache__" in path.parts
                or path.suffix == ".pyc"
            ):
                continue
            archive.write(path, path.relative_to(SRC_DIR).as_posix())
            file_count += 1
    if file_count == 0:
        raise SystemExit(f"No files found to package under {SRC_DIR}")
    return file_count


def main() -> int:
    handlers = configured_handlers()
    with tempfile.TemporaryDirectory(prefix="flashrush-lambda-") as tmp:
        tmp_path = Path(tmp)
        zip_path = tmp_path / "lambda_package.zip"
        extract_dir = tmp_path / "package"
        file_count = build_lambda_zip(zip_path)
        with zipfile.ZipFile(zip_path) as archive:
            archive.extractall(extract_dir)

        # Import only from the extracted Lambda package, not the source tree.
        blocked = {ROOT, SRC_DIR, ROOT / "scripts"}
        sys.path = [str(extract_dir)] + [
            entry
            for entry in sys.path
            if Path(entry or ".").resolve() not in blocked
        ]
        importlib.invalidate_caches()

        for handler in handlers:
            module_name, function_name = handler.rsplit(".", 1)
            module = importlib.import_module(module_name)
            module_file = Path(module.__file__ or "").resolve()
            if not module_file.is_relative_to(extract_dir.resolve()):
                raise SystemExit(
                    f"{handler} imported from {module_file}, not the built Lambda package"
                )
            function = getattr(module, function_name, None)
            if not callable(function):
                raise SystemExit(f"{handler} is not a callable handler in {module_name}")
            print(
                f"imported {handler} from "
                f"{module_file.relative_to(extract_dir.resolve()).as_posix()}"
            )

    print(
        f"Lambda packaging smoke test passed: {file_count} files, "
        f"{len(handlers)} handlers"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
