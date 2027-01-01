"""Offline documentation link and consistency checks."""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOC_PATHS = [
    ROOT / "README.md",
    ROOT / "SECURITY.md",
    ROOT / "CHANGELOG.md",
    ROOT / "CONTRIBUTING.md",
    *sorted((ROOT / "docs").rglob("*.md")),
]

FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
MARKDOWN_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\n]+)\)")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _normalized_lower(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


def _markdown_without_code(text: str) -> str:
    without_fences = FENCED_CODE_RE.sub("", text)
    return INLINE_CODE_RE.sub("", without_fences)


def _relative_links() -> list[tuple[Path, str, Path]]:
    links = []
    for path in DOC_PATHS:
        text = _markdown_without_code(_read(path))
        for raw_target in MARKDOWN_LINK_RE.findall(text):
            target = raw_target.strip()
            if target.startswith("<") and target.endswith(">"):
                target = target[1:-1].strip()
            if not target or target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            target = target.split()[0].split("#", 1)[0]
            if not target:
                continue
            resolved = (path.parent / target).resolve()
            links.append((path, target, resolved))
    return links


def test_markdown_relative_links_resolve_to_existing_paths():
    missing = [
        f"{path.relative_to(ROOT)} -> {target}"
        for path, target, resolved in _relative_links()
        if not resolved.exists()
    ]
    assert not missing


def test_cost_analysis_states_required_pricing_assumptions_and_sources():
    text = _read(ROOT / "docs" / "cost-analysis.md")
    lowered = _normalized_lower(text)

    assert "2026-12-31" in text
    assert "ap-south-1" in lowered
    assert "proposed region assumption" in lowered
    assert "pending confirmation" in lowered
    assert "free tier" in lowered
    assert "excluded" in lowered
    assert "three scenarios" in lowered
    for scenario in ("Scenario A", "Scenario B", "Scenario C"):
        assert scenario in text
    for total in ("**$6.09**", "**$83.96**", "**$787.28**"):
        assert total in text, total
    assert "all lambda invocations" in lowered
    assert "1 request/second" in text
    assert "$3.90" not in text

    for rate in (
        "$1.05",
        "$0.20",
        "$0.0000166667",
        "$0.40",
        "$0.71",
        "$0.1425",
        "$0.285",
        "$0.228",
        "$0.50",
        "$0.67",
        "$0.03",
        "$0.30",
        "$0.10",
        "$3.00",
        "$0.015",
        "$5.00",
        "$0.1093",
    ):
        assert rate in text, rate

    for url in (
        "https://aws.amazon.com/api-gateway/pricing/",
        "https://aws.amazon.com/lambda/pricing/",
        "https://aws.amazon.com/sqs/pricing/",
        "https://aws.amazon.com/dynamodb/pricing/on-demand/",
        "https://aws.amazon.com/sns/pricing/",
        "https://aws.amazon.com/cloudwatch/pricing/",
        "https://aws.amazon.com/cognito/pricing/",
        "https://aws.amazon.com/xray/pricing/",
        "https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/CostOptimization_StreamsUsage.html",
        "https://docs.aws.amazon.com/cognito/latest/developerguide/cognito-sign-in-feature-plans.html",
        "https://docs.aws.amazon.com/sns/latest/dg/sns-key-management.html",
    ):
        assert url in text, url

    for section in (
        "Fixed, usage-based, optional, and one-time costs",
        "Cost risks and proposed safeguards",
        "What is not included",
        "Local testing cost",
        "Cleanup / destroy instructions",
    ):
        assert section in text, section


def test_live_routes_and_flashrush_topology_are_documented_consistently():
    routes = (
        "POST /sales/{sale_id}/orders",
        "GET /orders/{order_id}",
        "GET /sales/{sale_id}/inventory",
    )
    for relative in ("README.md", "docs/architecture.md", "docs/requirements.md"):
        text = _read(ROOT / relative)
        for route in routes:
            assert route in text, (relative, route)
        assert "outbox" in text.lower(), relative
        assert "notification_dlq" in text, relative
        assert "orders_dlq" in text, relative
        assert "removed" in text.lower(), relative

    architecture = _read(ROOT / "docs" / "architecture.md")
    assert "maxReceiveCount (2)" not in architecture
    assert "default 3" in architecture
    assert "70% cheaper" not in architecture

    for relative in ("README.md", "docs/architecture.md", "docs/recruiter-guide.md"):
        text = _read(ROOT / relative)
        assert "Deployment-ready architecture" not in text, relative
        assert "API Gateway → validate_order (Lambda) → SQS" not in text, relative


def test_stale_cost_estimate_and_legacy_only_framing_are_removed_from_public_docs():
    for relative in ("README.md", "docs/deployment.md", "docs/recruiter-guide.md"):
        text = _read(ROOT / relative)
        assert "~$7–19/month" not in text, relative
        assert "$7-19/month" not in text, relative
        assert "docs/cost-analysis.md" in text, relative

    recruiter = _read(ROOT / "docs" / "recruiter-guide.md")
    assert "FlashRush" in recruiter
    assert "API Gateway → Lambda validation" not in recruiter
    assert "Implementation" in recruiter or "Status:" in recruiter


def test_load_testing_docs_explain_local_only_scope_and_separate_outcomes():
    text = _read(ROOT / "docs" / "load-testing.md")
    lowered = _normalized_lower(text)

    for phrase in (
        "local moto harness",
        "not aws lambda, api gateway, sqs, or dynamodb throughput or capacity",
        "all http requests",
        "not an order-processing rate",
        "same-key retry",
        "post-drain",
        "locust exit",
        "verify_inventory.py",
        "available + reserved == total_stock",
    ):
        assert phrase in lowered, phrase

    assert "client-side" in lowered
    assert "eventual" in lowered
    assert "same `idempotency-key`" in lowered or "same-key" in lowered
