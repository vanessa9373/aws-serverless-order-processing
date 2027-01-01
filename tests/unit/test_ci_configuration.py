"""Static tests for CI workflow, Dependabot, and pinned dependency configuration."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "ci.yml"
DEPENDABOT_PATH = ROOT / ".github" / "dependabot.yml"
REQUIREMENTS_PATH = ROOT / "requirements.txt"
LOADTEST_REQUIREMENTS_PATH = ROOT / "requirements-loadtest.txt"
PYPROJECT_PATH = ROOT / "pyproject.toml"
LOCUST_TEST_PATH = ROOT / "tests" / "unit" / "test_locustfile.py"


def _load_yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _steps(workflow: dict, job: str) -> list[dict]:
    return workflow["jobs"][job]["steps"]


def _run_commands(workflow: dict, job: str) -> str:
    return "\n".join(step.get("run", "") for step in _steps(workflow, job))


def _uses_steps(workflow: dict) -> list[tuple[str, dict]]:
    return [
        (job, step)
        for job, job_config in workflow["jobs"].items()
        for step in job_config["steps"]
        if "uses" in step
    ]


def test_workflow_triggers_and_least_privilege_permissions():
    workflow = _load_yaml(WORKFLOW_PATH)
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "main" in triggers["push"]["branches"]
    assert "main" in triggers["pull_request"]["branches"]
    assert workflow["permissions"] == {"contents": "read"}

    def walk(value):
        if isinstance(value, dict):
            for key, nested in value.items():
                if key == "permissions":
                    assert nested == {"contents": "read"}
                walk(nested)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(workflow)
    assert "write" not in WORKFLOW_PATH.read_text(encoding="utf-8")


def test_all_actions_pinned_to_verified_full_shas_with_version_comments():
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = _load_yaml(WORKFLOW_PATH)
    uses_steps = _uses_steps(workflow)
    assert uses_steps
    for _, step in uses_steps:
        uses = step["uses"]
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", uses), uses
    for line in workflow_text.splitlines():
        if "uses:" in line:
            assert re.search(
                r"uses:\s+[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+@[0-9a-f]{40}"
                r"\s+#\s+v\d+\.\d+\.\d+",
                line.strip(),
            ), line
    checkout_steps = [
        step for _, step in uses_steps if step["uses"].startswith("actions/checkout@")
    ]
    assert len(checkout_steps) == 2
    for step in checkout_steps:
        assert step["with"]["persist-credentials"] is False


def test_python_job_uses_python_312_and_exercises_loadtest_dependencies():
    workflow = _load_yaml(WORKFLOW_PATH)
    test_job = workflow["jobs"]["test"]
    assert test_job["env"]["FLASHRUSH_REQUIRE_LOCUST"] == "1"

    setup_python = [
        step
        for step in test_job["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert len(setup_python) == 1
    assert setup_python[0]["with"]["python-version"] == "3.12"
    assert setup_python[0]["with"]["cache"] == "pip"

    runs = _run_commands(workflow, "test")
    assert "python -m pip install -r requirements-loadtest.txt" in runs
    assert "python -m ruff check src tests scripts loadtests" in runs
    assert "python -m locust -f loadtests/locustfile.py --list" in runs
    assert "python scripts/smoke_lambda_package.py" in runs
    assert "python -m pytest tests/ -v" in runs


def test_dependency_audit_is_pinned_and_cannot_fail_silently():
    workflow = _load_yaml(WORKFLOW_PATH)
    runs = _run_commands(workflow, "test")
    assert "python -m pip install pip-audit==2.10.1" in runs
    audit_lines = [line for line in runs.splitlines() if "pip_audit" in line]
    assert len(audit_lines) == 1
    audit_command = " ".join(audit_lines[0].split())
    assert "-r requirements.txt" in audit_command
    assert "-r requirements-loadtest.txt" in audit_command
    assert "--strict" in audit_command
    assert "--ignore-vuln" not in audit_command
    assert "--no-deps" not in audit_command
    assert "|| true" not in runs
    assert "continue-on-error" not in WORKFLOW_PATH.read_text(encoding="utf-8")


def test_terraform_job_is_offline_validation_and_pinned_checkov_only():
    workflow = _load_yaml(WORKFLOW_PATH)
    terraform_job = workflow["jobs"]["terraform"]
    runs = _run_commands(workflow, "terraform")
    assert "terraform fmt -check -recursive" in runs
    assert "terraform init -backend=false -input=false" in runs
    assert "terraform validate" in runs
    assert "python -m pip install checkov==3.4.20" in runs
    assert "checkov -d infrastructure/terraform --compact --quiet" in runs
    assert "checkov -d infrastructure/bootstrap --compact --quiet" in runs
    bootstrap_steps = [
        step
        for step in terraform_job["steps"]
        if step.get("working-directory") == "infrastructure/bootstrap"
    ]
    assert len(bootstrap_steps) == 3
    bootstrap_runs = "\n".join(step["run"] for step in bootstrap_steps)
    assert "terraform fmt -check -recursive" in bootstrap_runs
    assert "terraform init -backend=false -input=false" in bootstrap_runs
    assert "terraform validate" in bootstrap_runs

    setup_terraform = [
        step
        for step in terraform_job["steps"]
        if step.get("uses", "").startswith("hashicorp/setup-terraform@")
    ]
    assert len(setup_terraform) == 1
    assert setup_terraform[0]["with"]["terraform_version"] == "1.17.3"

    forbidden = (
        "terraform plan",
        "terraform apply",
        "terraform destroy",
        "configure-aws-credentials",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "secrets.",
    )
    workflow_text = WORKFLOW_PATH.read_text(encoding="utf-8")
    for pattern in forbidden:
        assert pattern not in workflow_text
    for step in terraform_job["steps"]:
        if "uses" in step:
            assert not step["uses"].startswith("bridgecrewio/checkov-action")


def test_dependabot_covers_pip_actions_and_terraform_with_grouping():
    config = _load_yaml(DEPENDABOT_PATH)
    assert config["version"] == 2
    updates = {entry["package-ecosystem"]: entry for entry in config["updates"]}
    assert set(updates) == {"pip", "github-actions", "terraform"}
    assert updates["pip"]["directory"] == "/"
    assert updates["github-actions"]["directory"] == "/"
    terraform_entries = [
        entry for entry in config["updates"] if entry["package-ecosystem"] == "terraform"
    ]
    assert {entry["directory"] for entry in terraform_entries} == {
        "/infrastructure/terraform",
        "/infrastructure/bootstrap",
    }
    for entry in config["updates"]:
        assert entry["schedule"]["interval"] == "weekly"
        assert entry["open-pull-requests-limit"] <= 5
        assert entry["groups"]
        for group in entry["groups"].values():
            assert group["patterns"] == ["*"]
    assert updates["pip"]["groups"]["python-minor-patch"]["update-types"] == [
        "minor",
        "patch",
    ]
    assert updates["github-actions"]["groups"]["github-actions"]["update-types"] == [
        "minor",
        "patch",
    ]
    for entry in terraform_entries:
        assert entry["groups"]["terraform-providers"]["update-types"] == [
            "minor",
            "patch",
        ]


def test_requirements_and_ruff_target_are_pinned_for_python_312():
    for raw in REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        assert "==" in line and ">=" not in line and "<" not in line, raw

    loadtest_lines = [
        line.split("#", 1)[0].strip()
        for line in LOADTEST_REQUIREMENTS_PATH.read_text(encoding="utf-8").splitlines()
        if line.split("#", 1)[0].strip()
    ]
    assert "-r requirements.txt" in loadtest_lines
    assert any(line.startswith("locust==") for line in loadtest_lines)
    for line in loadtest_lines:
        if line.startswith("-r "):
            continue
        assert "==" in line and ">=" not in line

    assert 'target-version = "py312"' in PYPROJECT_PATH.read_text(encoding="utf-8")
    assert "FLASHRUSH_REQUIRE_LOCUST" in LOCUST_TEST_PATH.read_text(encoding="utf-8")
