"""Static security assertions for the Terraform API/auth/IAM topology.

These tests complement `terraform validate`/Checkov by pinning the Phase 8.1
security requirements that are otherwise only visible in HCL: every live route
is JWT/scope-protected, the legacy public route and invoke permission are gone,
inventory read/admin IAM is split, native throttling is configured, and the
HTTP API WAF limitation is documented.
"""
from __future__ import annotations

import re
from pathlib import Path

TERRAFORM_DIR = Path(__file__).resolve().parents[2] / "infrastructure" / "terraform"


def _read(name: str) -> str:
    return (TERRAFORM_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _blocks(text: str, kind: str) -> dict[tuple[str, str], str]:
    pattern = re.compile(
        rf'{kind}\s+"([^"]+)"\s+"([^"]+)"\s*\{{(.*?)\n\}}',
        re.DOTALL,
    )
    return {(resource_type, name): body for resource_type, name, body in pattern.findall(text)}


def test_cognito_user_pool_public_client_resource_server_and_authorizer():
    auth = _read("auth.tf")

    assert 'resource "aws_cognito_user_pool" "customers"' in auth
    assert "allow_admin_create_user_only = true" in auth
    assert 'mfa_configuration = "ON"' in auth

    client = _blocks(auth, "resource")[("aws_cognito_user_pool_client", "customers_app")]
    assert "generate_secret = false" in client
    assert '"ALLOW_USER_SRP_AUTH"' in client
    assert '"ALLOW_REFRESH_TOKEN_AUTH"' in client
    assert 'allowed_oauth_flows                  = ["code"]' in client
    assert "enable_token_revocation       = true" in client

    resource_server = _blocks(auth, "resource")[
        ("aws_cognito_resource_server", "orders_api")
    ]
    for scope in ("orders:write", "orders:read", "inventory:read"):
        assert f'scope_name        = "{scope}"' in resource_server

    assert (
        'orders_write_scope   = '
        '"${aws_cognito_resource_server.orders_api.identifier}/orders:write"'
    ) in auth
    assert (
        'orders_read_scope    = '
        '"${aws_cognito_resource_server.orders_api.identifier}/orders:read"'
    ) in auth
    assert (
        'inventory_read_scope = '
        '"${aws_cognito_resource_server.orders_api.identifier}/inventory:read"'
    ) in auth

    authorizer = _blocks(auth, "resource")[
        ("aws_apigatewayv2_authorizer", "cognito_jwt")
    ]
    assert 'authorizer_type  = "JWT"' in authorizer
    assert 'identity_sources = ["$request.header.Authorization"]' in authorizer
    assert (
        'issuer   = "https://cognito-idp.${var.aws_region}.amazonaws.com/'
        '${aws_cognito_user_pool.customers.id}"'
    ) in authorizer
    assert "audience = [aws_cognito_user_pool_client.customers_app.id]" in authorizer


def test_every_live_route_requires_jwt_and_expected_scope():
    api = _read("api_gateway.tf")
    routes = {
        body_route: body
        for (resource_type, _), body in _blocks(api, "resource").items()
        if resource_type == "aws_apigatewayv2_route"
        for body_route in [re.search(r'route_key\s*=\s*"([^"]+)"', body).group(1)]
    }

    assert set(routes) == {
        "POST /sales/{sale_id}/orders",
        "GET /orders/{order_id}",
        "GET /sales/{sale_id}/inventory",
    }
    expected_scopes = {
        "POST /sales/{sale_id}/orders": "local.orders_write_scope",
        "GET /orders/{order_id}": "local.orders_read_scope",
        "GET /sales/{sale_id}/inventory": "local.inventory_read_scope",
    }
    for route_key, scope in expected_scopes.items():
        body = routes[route_key]
        assert 'authorization_type   = "JWT"' in body
        assert "authorizer_id        = aws_apigatewayv2_authorizer.cognito_jwt.id" in body
        assert f"authorization_scopes = [{scope}]" in body


def test_legacy_public_order_route_and_validate_order_api_permission_removed():
    api = _read("api_gateway.tf")
    assert '"POST /orders"' not in api
    assert "allow_api_gateway_validate_order" not in api
    assert "aws_lambda_function.validate_order" not in api
    assert "validate_order" not in api


def test_every_active_traced_lambda_role_has_xray_permissions():
    lambda_tf = _read("lambda.tf")
    iam = _read("iam.tf")
    policies = _blocks(iam, "data")

    traced_roles: list[str] = []
    for (resource_type, _), body in _blocks(lambda_tf, "resource").items():
        if resource_type != "aws_lambda_function":
            continue
        if 'mode = "Active"' not in body:
            continue
        role_match = re.search(r"role\s*=\s*aws_iam_role\.([A-Za-z0-9_]+)\.arn", body)
        assert role_match, "active-traced Lambda must reference an IAM role"
        traced_roles.append(role_match.group(1))

    assert set(traced_roles) == {
        "validate_order",
        "process_order",
        "notify",
        "inventory",
        "inventory_admin",
        "place_order",
        "outbox_publisher",
        "order_status",
    }
    for role in traced_roles:
        policy = policies[("aws_iam_policy_document", role)]
        assert '"xray:PutTraceSegments"' in policy
        assert '"xray:PutTelemetryRecords"' in policy


def test_inventory_read_and_admin_iam_are_separated():
    iam = _read("iam.tf")
    policies = _blocks(iam, "data")

    read_policy = policies[("aws_iam_policy_document", "inventory")]
    assert '"dynamodb:Query"' in read_policy
    assert '"dynamodb:GetItem"' in read_policy
    for forbidden in (
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems",
    ):
        assert forbidden not in read_policy

    admin_policy = policies[("aws_iam_policy_document", "inventory_admin")]
    assert "dynamodb:PutItem" in admin_policy
    for forbidden in (
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:TransactWriteItems",
    ):
        assert forbidden not in admin_policy


def test_inventory_admin_has_no_api_route_or_invoke_permission():
    api = _read("api_gateway.tf")
    lambda_tf = _read("lambda.tf")
    iam = _read("iam.tf")

    assert "inventory_admin" not in api
    assert 'resource "aws_lambda_function" "inventory_admin"' in lambda_tf
    assert 'handler          = "handlers.inventory_admin.lambda_handler"' in lambda_tf
    assert "role             = aws_iam_role.inventory_admin.arn" in lambda_tf
    assert 'resource "aws_iam_role" "inventory_admin"' in iam
    assert "allow_api_gateway_inventory_admin" not in lambda_tf + iam


def test_native_http_api_throttling_is_configurable_and_positive():
    api = _read("api_gateway.tf")
    stage = _blocks(api, "resource")[("aws_apigatewayv2_stage", "default")]
    assert "throttling_burst_limit = var.api_throttle_burst_limit" in stage
    assert "throttling_rate_limit  = var.api_throttle_rate_limit" in stage

    variables = _read("variables.tf")
    for variable in ("api_throttle_rate_limit", "api_throttle_burst_limit"):
        block = re.search(
            rf'variable "{variable}" \{{(.*?)\n\}}', variables, re.DOTALL
        ).group(1)
        assert f"{variable} > 0" in block


def test_http_api_waf_limitation_is_documented_and_not_misconfigured():
    api = _read("api_gateway.tf")
    assert "WAF cannot be attached directly to an API Gateway HTTP" in api
    assert "CloudFront" in api and "REST API" in api
    terraform_text = "\n".join(path.read_text(encoding="utf-8") for path in TERRAFORM_DIR.glob("*.tf"))
    assert "aws_wafv2_web_acl_association" not in terraform_text
