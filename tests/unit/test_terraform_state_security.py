"""Static tests for Phase 8.6 Terraform state and deployment safeguards.

These tests complement `terraform validate` and Checkov by pinning:
- the future partial S3 backend and S3-native locking (no DynamoDB lock table);
- the separate, offline-validated state bootstrap bucket and its controls;
- `.gitignore` protection for local state, backend config, plans, logs, and
  credentials while keeping `.terraform.lock.hcl` tracked;
- explicit AWS account/region/environment safeguards and no embedded secrets;
- deletion protection for persistent resources without protecting disposable ones;
- read-only CI with no deployment path, AWS credentials, or secret usage.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MAIN_DIR = ROOT / "infrastructure" / "terraform"
BOOTSTRAP_DIR = ROOT / "infrastructure" / "bootstrap"
WORKFLOW_DIR = ROOT / ".github" / "workflows"
STATE_POLICY_TEST_BUCKET = "example-terraform-state-bucket"
STATE_POLICY_TEST_BUCKET_ARN = f"arn:aws:s3:::{STATE_POLICY_TEST_BUCKET}"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _main(name: str) -> str:
    return _read(MAIN_DIR / name)


def _bootstrap(name: str) -> str:
    return _read(BOOTSTRAP_DIR / name)


def _all_tf(directory: Path) -> str:
    return "\n".join(_read(path) for path in sorted(directory.glob("*.tf")))


def _blocks(text: str, kind: str = "resource") -> dict[tuple[str, str], str]:
    pattern = re.compile(
        rf'{kind}\s+"([^"]+)"\s+"([^"]+)"\s*\{{(.*?)\n\}}',
        re.DOTALL,
    )
    return {(resource_type, name): body for resource_type, name, body in pattern.findall(text)}


def _variable(text: str, name: str) -> str:
    match = re.search(rf'variable\s+"{re.escape(name)}"\s*\{{(.*?)\n\}}', text, re.DOTALL)
    assert match, f"variable {name} not found"
    return match.group(1)


def _normalized_lower(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


def _git_check_ignore(path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", "--", path],
        cwd=ROOT,
        check=False,
    )
    assert result.returncode in (0, 1), f"git check-ignore failed for {path}: {result.returncode}"
    return result.returncode == 0


def _braced_block(text: str, open_brace: int) -> tuple[str, int]:
    """Return the body and end index of a brace-delimited HCL block."""
    assert text[open_brace] == "{"
    depth = 0
    in_string = False
    escaped = False
    for index in range(open_brace, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_brace + 1 : index], index + 1
    raise AssertionError("unbalanced HCL block")


def _hcl_block(text: str, keyword: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(keyword)}\s*\{{", text)
    assert match, f"{keyword} block not found"
    body, _ = _braced_block(text, match.end() - 1)
    return body


def _nested_blocks(text: str, keyword: str) -> list[str]:
    blocks: list[str] = []
    pattern = re.compile(rf"\b{re.escape(keyword)}\s*\{{")
    position = 0
    while True:
        match = pattern.search(text, position)
        if match is None:
            return blocks
        body, position = _braced_block(text, match.end() - 1)
        blocks.append(body)


def _hcl_string_attribute(block: str, name: str) -> str:
    match = re.search(rf'(?m)^\s*{re.escape(name)}\s*=\s*"((?:[^"\\]|\\.)*)"', block)
    assert match, f"{name} not found"
    return match.group(1)


def _hcl_list_attribute(block: str, name: str) -> list[str]:
    """Parse a simple HCL list of quoted strings and/or bare expressions."""
    match = re.search(rf"(?ms)^\s*{re.escape(name)}\s*=\s*\[(.*?)\]", block)
    assert match, f"{name} not found"
    body = match.group(1)
    items: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char.isspace() or char == ",":
            index += 1
            continue
        if char == '"':
            end = index + 1
            while end < len(body):
                if body[end] == "\\":
                    end += 2
                    continue
                if body[end] == '"':
                    break
                end += 1
            assert end < len(body), f"unterminated string in {name}"
            items.append(body[index + 1 : end])
            index = end + 1
            continue
        end = index
        while end < len(body) and body[end] not in ",\n\r":
            end += 1
        expression = body[index:end].strip()
        assert expression, f"empty item in {name}"
        items.append(expression)
        index = end
    return items


def _hcl_expression_attribute(block: str, name: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(name)}\s*=\s*([^\n#]+?)\s*$", block)
    assert match, f"{name} not found"
    return match.group(1).strip()


def _variable_default_string(variables: str, name: str) -> str:
    body = _variable(variables, name)
    match = re.search(r'(?m)^\s*default\s*=\s*"([^"]*)"', body)
    assert match, f"default for variable {name} not found"
    return match.group(1)


def _variable_default_list(variables: str, name: str) -> list[str]:
    body = _variable(variables, name)
    match = re.search(r"(?ms)^\s*default\s*=\s*\[(.*?)\]", body)
    assert match, f"list default for variable {name} not found"
    return re.findall(r'"([^"]+)"', match.group(1))


def _render_hcl_template(value: str, context: dict[str, str]) -> str:
    if value in context:
        return context[value]

    def substitute(match: re.Match[str]) -> str:
        expression = match.group(1).strip()
        assert expression in context, f"unsupported interpolation: {expression}"
        return context[expression]

    rendered = re.sub(r"\$\{([^}]+)\}", substitute, value)
    assert "${" not in rendered, f"unresolved interpolation in {rendered}"
    return rendered


def _generated_state_access_policy_documents() -> dict[str, dict]:
    """Render the actual `aws_iam_policy_document.terraform_state_access` HCL.

    Terraform evaluates this data source locally, but running a plan is prohibited
    by the offline safeguard rules. This helper parses the real HCL data block and
    evaluates its `for_each` per environment into the IAM policy document JSON the
    provider emits, so tests assert on actual policy actions, resources, and
    conditions rather than variable names or documentation prose.
    """
    main_tf = _bootstrap("main.tf")
    variables_tf = _bootstrap("variables.tf")
    data_sources = _blocks(main_tf, "data")
    policy_document = data_sources[("aws_iam_policy_document", "terraform_state_access")]
    assert _hcl_expression_attribute(policy_document, "for_each") == "var.environments"

    environments = _variable_default_list(variables_tf, "environments")
    assert set(environments) == {"dev", "staging", "production"}

    # Verify the locals feeding the policy templates are derived from the real
    # bucket resource and validated prefix variable, rather than trusting the
    # renderer's injected context.
    resources = _blocks(main_tf)
    bucket = resources[("aws_s3_bucket", "terraform_state")]
    assert _hcl_expression_attribute(bucket, "bucket") == "var.state_bucket_name"
    locals_body = _hcl_block(main_tf, "locals")
    assert (
        _hcl_expression_attribute(locals_body, "bucket_arn")
        == "aws_s3_bucket.terraform_state.arn"
    )
    prefix_expression = _hcl_expression_attribute(locals_body, "state_key_prefix")
    assert re.fullmatch(r'trim\(var\.state_key_prefix,\s*"/"\)', prefix_expression)

    prefix = _variable_default_string(variables_tf, "state_key_prefix").strip("/")
    base_context = {
        "local.bucket_arn": STATE_POLICY_TEST_BUCKET_ARN,
        "local.state_key_prefix": prefix,
    }

    statement_bodies = _nested_blocks(policy_document, "statement")
    assert statement_bodies
    documents: dict[str, dict] = {}
    for environment in environments:
        context = {**base_context, "each.value": environment}
        statements: list[dict[str, object]] = []
        for body in statement_bodies:
            statement: dict[str, object] = {
                "Sid": _hcl_string_attribute(body, "sid"),
                "Effect": _hcl_string_attribute(body, "effect"),
                "Action": [
                    _render_hcl_template(action, context)
                    for action in _hcl_list_attribute(body, "actions")
                ],
                "Resource": [
                    _render_hcl_template(resource, context)
                    for resource in _hcl_list_attribute(body, "resources")
                ],
            }
            conditions: dict[str, dict[str, list[str]]] = {}
            for condition in _nested_blocks(body, "condition"):
                test = _hcl_string_attribute(condition, "test")
                variable = _hcl_string_attribute(condition, "variable")
                values = [
                    _render_hcl_template(value, context)
                    for value in _hcl_list_attribute(condition, "values")
                ]
                conditions.setdefault(test, {}).setdefault(variable, []).extend(values)
            if conditions:
                statement["Condition"] = conditions
            statements.append(statement)
        documents[environment] = {
            "Version": "2012-10-17",
            "Statement": statements,
        }
    return documents


def test_application_terraform_uses_partial_s3_backend_with_native_locking():
    provider = _main("provider.tf")
    assert re.search(r'required_version\s*=\s*">=\s*1\.11(?:\.0)?"', provider)

    backend_match = re.search(r'backend\s+"s3"\s*\{(.*?)\n\s*\}', provider, re.DOTALL)
    assert backend_match, "partial S3 backend block is missing"
    backend = backend_match.group(1)
    assert "encrypt" in backend and re.search(r"encrypt\s*=\s*true", backend)
    assert re.search(r"use_lockfile\s*=\s*true", backend)
    for forbidden in (
        "bucket",
        "key",
        "region",
        "dynamodb_table",
        "access_key",
        "secret_key",
        "session_token",
    ):
        assert forbidden not in backend, f"backend must not hardcode {forbidden}"

    all_main = _all_tf(MAIN_DIR)
    assert not re.search(r"\bdynamodb_table\s*=", all_main)
    assert not re.search(
        r'resource\s+"aws_dynamodb_table"\s+"[^"]*(?:lock|state)[^"]*"', all_main
    )

    example = _read(MAIN_DIR / "backend.hcl.example")
    assert 'bucket = "REPLACE_WITH_STATE_BUCKET_NAME"' in example
    assert 'key    = "flashrush/REPLACE_WITH_ENVIRONMENT/terraform.tfstate"' in example
    assert 'region = "us-east-1"' in example
    assert "REPLACE_WITH_ENVIRONMENT" in example
    assert not re.search(r"\b\d{12}\b", example)
    for forbidden in ("access_key", "secret_key", "session_token", "AKIA"):
        assert forbidden not in example

    for environment in ("dev", "staging", "production"):
        env_example = _read(MAIN_DIR / f"backend.{environment}.hcl.example")
        assert 'bucket = "REPLACE_WITH_STATE_BUCKET_NAME"' in env_example
        assert f'key    = "flashrush/{environment}/terraform.tfstate"' in env_example
        assert 'region = "us-east-1"' in env_example
        assert environment in env_example
        assert "backend.hcl" in env_example
        assert not re.search(r"\b\d{12}\b", env_example)
        for forbidden in ("access_key", "secret_key", "session_token", "AKIA"):
            assert forbidden not in env_example


def test_bootstrap_state_bucket_security_controls():
    bootstrap_all = _all_tf(BOOTSTRAP_DIR)
    main_all = _all_tf(MAIN_DIR)
    assert 'resource "aws_s3_bucket"' not in main_all
    assert 'resource "aws_s3_bucket" "terraform_state"' in bootstrap_all

    resources = _blocks(bootstrap_all)
    data_sources = _blocks(bootstrap_all, "data")

    bucket = resources[("aws_s3_bucket", "terraform_state")]
    assert re.search(r"force_destroy\s*=\s*false", bucket)
    assert "lifecycle {" in bucket and "prevent_destroy = true" in bucket
    for skipped_check in ("CKV_AWS_18", "CKV_AWS_144", "CKV_AWS_145", "CKV2_AWS_62"):
        assert f"checkov:skip={skipped_check}" in bucket

    ownership = resources[("aws_s3_bucket_ownership_controls", "terraform_state")]
    assert 'object_ownership = "BucketOwnerEnforced"' in ownership

    public_access = resources[("aws_s3_bucket_public_access_block", "terraform_state")]
    for setting in (
        "block_public_acls",
        "block_public_policy",
        "ignore_public_acls",
        "restrict_public_buckets",
    ):
        assert re.search(rf"{setting}\s*=\s*true", public_access)
        assert re.search(rf"{setting}\s*=\s*false", public_access) is None

    versioning = resources[("aws_s3_bucket_versioning", "terraform_state")]
    assert 'status = "Enabled"' in versioning

    encryption = resources[
        ("aws_s3_bucket_server_side_encryption_configuration", "terraform_state")
    ]
    assert 'sse_algorithm = "AES256"' in encryption

    policy_doc = data_sources[("aws_iam_policy_document", "terraform_state_bucket")]
    assert 'effect = "Deny"' in policy_doc
    assert "aws:SecureTransport" in policy_doc
    assert 'values   = ["false"]' in policy_doc or 'values = ["false"]' in policy_doc
    assert 'actions = ["s3:*"]' in policy_doc
    assert "principals" in policy_doc and 'identifiers = ["*"]' in policy_doc
    assert "local.bucket_arn" in policy_doc

    bucket_policy = resources[("aws_s3_bucket_policy", "terraform_state")]
    assert "data.aws_iam_policy_document.terraform_state_bucket.json" in bucket_policy

    lifecycle = resources[("aws_s3_bucket_lifecycle_configuration", "terraform_state")]
    assert "abort_incomplete_multipart_upload" in lifecycle
    assert "days_after_initiation = 7" in lifecycle
    assert "noncurrent_version_expiration" in lifecycle
    assert "noncurrent_days = 365" in lifecycle
    assert re.search(r"(?m)^\s*expiration\s*\{", lifecycle) is None

    environments = _variable(_bootstrap("variables.tf"), "environments")
    assert "set(string)" in environments
    assert re.search(r"default\s*=\s*\[", environments)
    for environment in ("dev", "staging", "production"):
        assert f'"{environment}"' in environments
    assert "contains(" in environments and "alltrue(" in environments

    access_doc = data_sources[("aws_iam_policy_document", "terraform_state_access")]
    assert "for_each = var.environments" in access_doc
    assert "local.state_objects" not in bootstrap_all

    policy_resource = resources[("aws_iam_policy", "terraform_state_access")]
    assert "for_each = var.environments" in policy_resource
    assert re.search(
        r'name\s*=\s*"\$\{var\.project_name\}-\$\{each\.value\}-terraform-state-access"',
        policy_resource,
    )
    assert "data.aws_iam_policy_document.terraform_state_access[each.value].json" in policy_resource
    assert "Environment = each.value" in policy_resource


def test_state_bucket_is_separate_bootstrap_configuration_and_validated_offline():
    assert (BOOTSTRAP_DIR / "main.tf").exists()
    assert (BOOTSTRAP_DIR / ".terraform.lock.hcl").exists()
    bootstrap_provider = _bootstrap("provider.tf")
    assert not re.search(r'^\s*backend\s+"', bootstrap_provider, re.MULTILINE)
    assert re.search(r'required_version\s*=\s*">=\s*1\.11(?:\.0)?"', bootstrap_provider)
    assert re.search(r'version\s*=\s*"~>\s*5\.0"', bootstrap_provider)
    assert 'resource "aws_s3_bucket"' in _bootstrap("main.tf")

    example = _read(MAIN_DIR / "backend.hcl.example")
    assert "infrastructure/bootstrap" in example
    assert "terraform init -backend-config=backend.hcl" in example
    assert "never commit" in example.lower()

    outputs = _bootstrap("outputs.tf")
    assert 'output "state_keys"' in outputs
    assert 'output "terraform_state_access_policy_arns"' in outputs
    assert "for env in var.environments : env =>" in outputs
    assert "aws_iam_policy.terraform_state_access : env => policy.arn" in outputs


def test_generated_state_access_policy_documents_scope_state_and_lock_objects():
    documents = _generated_state_access_policy_documents()
    assert set(documents) == {"dev", "staging", "production"}
    prefix = _variable_default_string(_bootstrap("variables.tf"), "state_key_prefix").strip("/")

    for environment, policy in documents.items():
        state_key = f"{prefix}/{environment}/terraform.tfstate"
        lock_key = f"{state_key}.tflock"
        state_arn = f"{STATE_POLICY_TEST_BUCKET_ARN}/{state_key}"
        lock_arn = f"{STATE_POLICY_TEST_BUCKET_ARN}/{lock_key}"

        statements = {statement["Sid"]: statement for statement in policy["Statement"]}
        assert set(statements) == {
            "ReadWriteStateObject",
            "ReadWriteDeleteStateLockObject",
            "ListStateEnvironmentPaths",
        }
        assert all(statement["Effect"] == "Allow" for statement in policy["Statement"])

        state_statement = statements["ReadWriteStateObject"]
        assert set(state_statement["Action"]) == {"s3:GetObject", "s3:PutObject"}
        assert "s3:DeleteObject" not in state_statement["Action"]
        assert state_statement["Resource"] == [state_arn]
        assert "Condition" not in state_statement

        lock_statement = statements["ReadWriteDeleteStateLockObject"]
        assert set(lock_statement["Action"]) == {
            "s3:GetObject",
            "s3:PutObject",
            "s3:DeleteObject",
        }
        assert lock_statement["Resource"] == [lock_arn]
        assert "Condition" not in lock_statement

        list_statement = statements["ListStateEnvironmentPaths"]
        assert list_statement["Action"] == ["s3:ListBucket"]
        assert list_statement["Resource"] == [STATE_POLICY_TEST_BUCKET_ARN]
        condition = list_statement["Condition"]
        assert set(condition) == {"StringEquals"}
        assert set(condition["StringEquals"]) == {"s3:prefix"}
        prefix_values = condition["StringEquals"]["s3:prefix"]
        assert len(prefix_values) == 2
        assert set(prefix_values) == {state_key, lock_key}

        delete_statements = [
            statement
            for statement in policy["Statement"]
            if "s3:DeleteObject" in statement["Action"]
        ]
        assert len(delete_statements) == 1
        assert delete_statements[0]["Sid"] == "ReadWriteDeleteStateLockObject"
        assert delete_statements[0]["Resource"] == [lock_arn]
        assert all(
            not resource.endswith("/terraform.tfstate")
            for resource in delete_statements[0]["Resource"]
        )

        bucket_actions = {
            action
            for statement in policy["Statement"]
            if STATE_POLICY_TEST_BUCKET_ARN in statement["Resource"]
            for action in statement["Action"]
        }
        assert bucket_actions == {"s3:ListBucket"}
        all_actions = {
            action for statement in policy["Statement"] for action in statement["Action"]
        }
        assert all_actions == {
            "s3:ListBucket",
            "s3:GetObject",
            "s3:PutObject",
            "s3:DeleteObject",
        }


def test_generated_state_access_policy_documents_isolate_environments_and_forbid_wildcards():
    documents = _generated_state_access_policy_documents()
    prefix = _variable_default_string(_bootstrap("variables.tf"), "state_key_prefix").strip("/")

    for environment, policy in documents.items():
        serialized = json.dumps(policy, sort_keys=True)
        state_key = f"{prefix}/{environment}/terraform.tfstate"
        lock_key = f"{state_key}.tflock"
        expected_object_arns = {
            f"{STATE_POLICY_TEST_BUCKET_ARN}/{state_key}",
            f"{STATE_POLICY_TEST_BUCKET_ARN}/{lock_key}",
        }
        object_arns = {
            resource
            for statement in policy["Statement"]
            for resource in statement["Resource"]
            if resource != STATE_POLICY_TEST_BUCKET_ARN
        }
        assert object_arns == expected_object_arns

        for other in set(documents) - {environment}:
            other_state_key = f"{prefix}/{other}/terraform.tfstate"
            assert other_state_key not in serialized
            assert f"{other_state_key}.tflock" not in serialized
            assert f"/{other}/" not in serialized

        assert "s3:*" not in serialized
        for statement in policy["Statement"]:
            for action in statement["Action"]:
                assert "*" not in action
            for resource in statement["Resource"]:
                assert "*" not in resource
            for condition_test in statement.get("Condition", {}).values():
                for values in condition_test.values():
                    for value in values:
                        assert "*" not in value


def test_gitignore_protects_state_and_credentials_and_keeps_lockfile():
    ignored = [
        "terraform.tfstate",
        "infrastructure/terraform/terraform.tfstate",
        "infrastructure/bootstrap/terraform.tfstate.backup",
        "infrastructure/terraform/terraform.tfstate.1234567890",
        "infrastructure/terraform/terraform.tfstate.lock.info",
        ".terraform/providers/registry.terraform.io/hashicorp/aws/provider",
        "infrastructure/terraform/.terraform/providers/provider",
        "infrastructure/bootstrap/.terraform/providers/provider",
        "infrastructure/terraform/backend.hcl",
        "infrastructure/terraform/backend.dev.hcl",
        "infrastructure/bootstrap/backend.production.hcl",
        "infrastructure/terraform/state.tfbackend",
        "infrastructure/terraform/terraform.tfvars",
        "infrastructure/terraform/prod.tfvars.json",
        "infrastructure/bootstrap/secrets.auto.tfvars",
        "infrastructure/terraform/plan.tfplan",
        "infrastructure/terraform/plan.tfplan.json",
        "infrastructure/terraform/crash.log",
        "infrastructure/terraform/crash.2026-12-31.log",
        "infrastructure/terraform/override.tf",
        "infrastructure/terraform/override.tf.json",
        "infrastructure/terraform/custom_override.tf",
        "infrastructure/terraform/terraform.tfstate.d/dev/terraform.tfstate",
        ".aws/credentials",
        "credentials",
        "credentials.json",
        "secrets/credentials",
        "private.pem",
        "private.key",
        "cert.p12",
        "cert.pfx",
        ".env",
        ".env.local",
        ".env.production",
        ".terraformrc",
        "terraform.rc",
    ]
    for path in ignored:
        assert _git_check_ignore(path), f"{path} should be ignored"

    not_ignored = [
        "infrastructure/terraform/.terraform.lock.hcl",
        "infrastructure/bootstrap/.terraform.lock.hcl",
        "infrastructure/terraform/backend.hcl.example",
        "infrastructure/terraform/backend.dev.hcl.example",
        "infrastructure/terraform/backend.staging.hcl.example",
        "infrastructure/terraform/backend.production.hcl.example",
        ".env.example",
        "results/.gitkeep",
        "README.md",
        "docs/deployment.md",
        "infrastructure/terraform/provider.tf",
    ]
    for path in not_ignored:
        assert not _git_check_ignore(path), f"{path} must remain trackable"

    tracked = subprocess.run(
        ["git", "ls-files"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.splitlines()
    forbidden_tracked = [
        path
        for path in tracked
        if (
            path.endswith(".tfstate")
            or ".tfstate." in Path(path).name
            or ".terraform/" in path
            or Path(path).name in {"backend.hcl", "crash.log", "credentials", ".terraformrc", "terraform.rc"}
            or re.fullmatch(r"backend\..*\.hcl", Path(path).name)
            or path.endswith((".tfplan", ".tfvars", ".tfvars.json", ".pem", ".key", ".p12", ".pfx"))
            or (Path(path).name.startswith(".env") and Path(path).name != ".env.example")
        )
    ]
    assert not forbidden_tracked, f"state/secret files are tracked: {forbidden_tracked}"


def test_account_region_and_environment_safeguards():
    main_provider = _main("provider.tf")
    bootstrap_provider = _bootstrap("provider.tf")
    for provider in (main_provider, bootstrap_provider):
        assert "allowed_account_ids = [var.expected_aws_account_id]" in provider
        assert "region = var.aws_region" in provider
        non_comment_lines = "\n".join(
            line.split("#", 1)[0] for line in provider.splitlines()
        )
        for forbidden in (
            "access_key",
            "secret_key",
            "session_token",
            "profile",
            "assume_role",
            "shared_credentials_file",
        ):
            assert not re.search(rf"\b{forbidden}\s*=", non_comment_lines)

    for variables in (_main("variables.tf"), _bootstrap("variables.tf")):
        account = _variable(variables, "expected_aws_account_id")
        assert "default" not in account
        assert "can(regex(" in account and "^[0-9]{12}$" in account
        region = _variable(variables, "aws_region")
        assert re.search(r'default\s*=\s*"us-east-1"', region)
        assert not re.search(r'default\s*=\s*"ap-south-1"', region)
        assert "can(regex(" in region

    main_variables = _main("variables.tf")
    environment = _variable(main_variables, "environment")
    for env_name in ("dev", "staging", "production"):
        assert f'"{env_name}"' in environment
    assert "contains(" in environment

    main_provider_block = re.search(
        r'provider\s+"aws"\s*\{(.*?)\n\}', main_provider, re.DOTALL
    )
    assert main_provider_block
    assert "default_tags" in main_provider_block.group(1)
    assert "Environment = var.environment" in main_provider_block.group(1)

    for tf_file in list(MAIN_DIR.glob("*.tf")) + list(BOOTSTRAP_DIR.glob("*.tf")) + [
        MAIN_DIR / "backend.hcl.example"
    ]:
        text = _read(tf_file)
        assert not re.search(r"(?<!\d)\d{12}(?!\d)", text), f"hardcoded account ID in {tf_file}"
        assert not re.search(r"AKIA[0-9A-Z]{16}", text), f"AWS key ID in {tf_file}"
        assert "BEGIN PRIVATE KEY" not in text
        assert "BEGIN RSA PRIVATE KEY" not in text


def test_persistent_resource_protections_and_pitr_are_configured():
    dynamodb = _main("dynamodb.tf")
    resources = _blocks(dynamodb)
    tables = {
        name: body
        for (resource_type, name), body in resources.items()
        if resource_type == "aws_dynamodb_table"
    }
    assert set(tables) == {"orders", "inventory", "idempotency", "outbox"}
    for name, body in tables.items():
        assert re.search(r"deletion_protection_enabled\s*=\s*true", body), name
        assert "lifecycle {" in body and "prevent_destroy = true" in body, name
        assert "point_in_time_recovery {" in body and "enabled = true" in body, name

    auth = _main("auth.tf")
    auth_resources = _blocks(auth)
    pool = auth_resources[("aws_cognito_user_pool", "customers")]
    assert 'deletion_protection = "ACTIVE"' in pool
    assert "lifecycle {" in pool and "prevent_destroy = true" in pool

    # Protection is scoped to persistent data/identity resources and the state
    # bucket; disposable queues/functions/logs are deliberately left changeable.
    main_all = _all_tf(MAIN_DIR)
    assert main_all.count("prevent_destroy = true") == 5
    bootstrap_all = _all_tf(BOOTSTRAP_DIR)
    assert bootstrap_all.count("prevent_destroy = true") == 1

    sqs = _main("sqs.tf")
    queues = {
        name: body
        for (resource_type, name), body in _blocks(sqs).items()
        if resource_type == "aws_sqs_queue"
    }
    assert queues["orders_queue"]
    assert "message_retention_seconds  = 345600" in queues["orders_queue"]
    assert "deadLetterTargetArn = aws_sqs_queue.orders_dlq.arn" in queues["orders_queue"]
    assert "maxReceiveCount     = var.sqs_max_receive_count" in queues["orders_queue"]
    assert "visibility_timeout_seconds = var.sqs_visibility_timeout_seconds" in queues[
        "orders_queue"
    ]
    for dlq_name in ("orders_dlq", "outbox_publisher_dlq", "notification_dlq"):
        assert "message_retention_seconds = 1209600" in queues[dlq_name], dlq_name
        assert "sqs_managed_sse_enabled   = true" in queues[dlq_name], dlq_name
        assert "prevent_destroy" not in queues[dlq_name]
    assert "prevent_destroy" not in sqs

    for disposable_file in (
        "api_gateway.tf",
        "cloudwatch.tf",
        "cloudwatch_dashboard.tf",
        "iam.tf",
        "lambda.tf",
        "sns.tf",
    ):
        assert "prevent_destroy" not in _main(disposable_file), disposable_file


def test_ci_workflow_and_dependabot_cannot_deploy_or_access_aws():
    workflow_files = sorted(WORKFLOW_DIR.glob("*.y*ml"))
    assert [path.name for path in workflow_files] == ["ci.yml"]
    workflow_text = _read(WORKFLOW_DIR / "ci.yml")
    workflow = yaml.safe_load(workflow_text)
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert set(triggers) == {"push", "pull_request"}
    assert "pull_request_target" not in triggers
    assert workflow["permissions"] == {"contents": "read"}

    forbidden_workflow_text = (
        "write",
        "secrets.",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_REGION",
        "configure-aws-credentials",
        "id-token",
        "role-to-assume",
        "terraform plan",
        "terraform apply",
        "terraform destroy",
        "terraform import",
        "terraform state",
        "migrate-state",
        "continue-on-error",
        "|| true",
        "workflow_dispatch",
    )
    for pattern in forbidden_workflow_text:
        assert pattern not in workflow_text, pattern

    for job_name, job in workflow["jobs"].items():
        assert "environment" not in job, job_name
        assert "permissions" not in job or job["permissions"] == {"contents": "read"}
        runs = "\n".join(step.get("run", "") for step in job["steps"])
        for line in runs.splitlines():
            stripped = line.strip()
            if stripped.startswith("terraform init"):
                assert "-backend=false" in stripped and "-input=false" in stripped, line
            if stripped.startswith("checkov"):
                assert "--compact --quiet" in stripped

    runs = "\n".join(
        step.get("run", "")
        for job in workflow["jobs"].values()
        for step in job["steps"]
    )
    assert "terraform fmt -check -recursive" in runs
    assert "terraform init -backend=false -input=false" in runs
    assert "terraform validate" in runs
    assert "infrastructure/bootstrap" in workflow_text
    assert "checkov -d infrastructure/terraform --compact --quiet" in runs
    assert "checkov -d infrastructure/bootstrap --compact --quiet" in runs

    dependabot_text = _read(ROOT / ".github" / "dependabot.yml")
    dependabot = yaml.safe_load(dependabot_text)
    assert dependabot["version"] == 2
    for forbidden in (
        "terraform plan",
        "terraform apply",
        "terraform destroy",
        "migrate-state",
        "configure-aws-credentials",
        "secrets.",
        "workflow_dispatch",
    ):
        assert forbidden not in dependabot_text
    ecosystems = {entry["package-ecosystem"] for entry in dependabot["updates"]}
    assert ecosystems == {"pip", "github-actions", "terraform"}


def _doc(name: str) -> str:
    return _read(ROOT / name)


def test_documentation_distinguishes_state_status_and_security_requirements():
    deployment = _normalized_lower(_doc("docs/deployment.md"))
    security = _normalized_lower(_doc("docs/security.md"))
    cost = _normalized_lower(_doc("docs/cost-analysis.md"))
    limitations = _normalized_lower(_doc("docs/limitations.md"))
    testing = _normalized_lower(_doc("docs/testing.md"))
    readme = _normalized_lower(_doc("README.md"))

    for label in (
        "implemented and locally validated",
        "configured but not deployed",
        "proposed for future deployment",
    ):
        assert label in deployment, label

    for phrase in (
        "local state",
        "remote state",
        "state bucket",
        "versioning",
        "public access",
        "bucketownerenforced",
        "securetransport",
        "use_lockfile = true",
        "no dynamodb",
        "allowed_account_ids",
        "expected_aws_account_id",
        "aws_region",
        "ap-south-1",
        "us-east-1",
        "deletion protection",
        "prevent_destroy",
        "billing budget",
        "spending alerts",
        "intentional replacement",
        "migrate-state",
        "not executed",
    ):
        assert phrase in deployment, phrase

    for key in (
        "flashrush/dev/terraform.tfstate",
        "flashrush/staging/terraform.tfstate",
        "flashrush/production/terraform.tfstate",
    ):
        assert key in _doc("docs/deployment.md"), key
        assert key in _doc("docs/security.md"), key

    for phrase in (
        "per-environment",
        "s3:prefix",
        "terraform_state_access_policy_arns",
        "backend.dev.hcl.example",
        "backend.staging.hcl.example",
        "backend.production.hcl.example",
        ">= 1.11.0",
        ".tflock",
        "stringequals",
        "s3:deleteobject",
        "state object",
        "lock object",
    ):
        assert phrase in deployment, phrase
    for phrase in (
        "per-environment",
        "s3:prefix",
        "not attached",
        ">= 1.11.0",
        ".tflock",
        "stringequals",
        "s3:deleteobject",
        "state object",
        "lock object",
    ):
        assert phrase in security, phrase

    for phrase in (
        "phase 8.6",
        "s3 remote state",
        "state bucket",
        "versioning",
        "bucketownerenforced",
        "securetransport",
        "use_lockfile",
        "allowed_account_ids",
        "expected_aws_account_id",
        "deletion protection",
        "prevent_destroy",
        "billing budget",
        "spending alerts",
        "not implemented",
        "local state",
    ):
        assert phrase in security, phrase

    for phrase in (
        "billing budget",
        "spending alerts",
        "logs",
        "retries",
        "polling",
        "data transfer",
        "monitoring",
        "not a guarantee",
        "local state",
        "state bucket",
        "allowed_account_ids",
        "prevent_destroy",
        "billing alarms",
        "not implemented",
        "deletion protection",
        "s3",
    ):
        assert phrase in cost, phrase

    for phrase in (
        "phase 8.6",
        "remote backend",
        "state bucket",
        "migration",
        "billing",
        "budget",
        "deployment workflow",
        "prevent_destroy",
        "not live",
        "billing",
    ):
        assert phrase in limitations, phrase

    for phrase in (
        "infrastructure/bootstrap",
        "terraform init -backend=false",
        "checkov -d infrastructure/bootstrap",
        "test_terraform_state_security.py",
        "phase 8.6",
        "migrate-state",
        "no aws deployment",
    ):
        assert phrase in testing, phrase

    for phrase in (
        "phase 8.6",
        "local state",
        "remote state",
        "bootstrap",
        "backend",
        "billing budget",
        "state bucket",
        "deployment.md",
    ):
        assert phrase in readme, phrase


def test_cost_documentation_matches_protection_and_billing_gaps():
    cost = _normalized_lower(_doc("docs/cost-analysis.md"))
    assert "pitr enabled on all four" in cost
    assert "400-day retention" in cost
    assert "state bucket" in cost
    assert "not included" in cost
    assert "billing alarms" in cost
    assert "cost allocation" in cost
    assert "environment" in cost
    assert "no aws budgets" in cost
    assert "deletion protection" in cost
    assert "not a guarantee" in cost
    for risk in ("logs", "retries", "polling", "data transfer", "monitoring"):
        assert risk in cost, risk
