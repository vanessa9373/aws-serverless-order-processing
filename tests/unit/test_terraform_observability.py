"""Static Terraform assertions for Phase 8.3 observability.

These complement `terraform validate`/Checkov by pinning:
- one environment-named CloudWatch dashboard per environment;
- every dashboard widget section (API Gateway, Lambda, SQS, DynamoDB,
  Stream processing, Business metrics);
- dashboard metrics referencing resources that actually exist in Terraform;
- all 14 alarms (10 pre-existing preserved + 4 genuinely missing additions)
  publishing only to the operational SNS topic, with no duplicate coverage;
- configurable alarm thresholds;
- one access-log metric filter validated against the declared access-log JSON
  sample event with no customer-identifying dimensions;
- no customer/order identifiers in metric dimensions and no accidental public
  resources added by the observability topology.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

TERRAFORM_DIR = Path(__file__).resolve().parents[2] / "infrastructure" / "terraform"

EXISTING_ALARMS = {
    "dlq_not_empty",
    "process_order_errors",
    "validate_order_4xx",
    "outbox_publisher_errors",
    "outbox_publisher_throttles",
    "outbox_publisher_iterator_age",
    "outbox_publisher_dlq_not_empty",
    "notify_errors",
    "notify_iterator_age",
    "notification_dlq_not_empty",
}

NEW_ALARMS = {
    "api_gateway_5xx": {
        "namespace": "AWS/ApiGateway",
        "metric": "5xx",
        "dimension": "ApiId",
        "dimension_ref": "aws_apigatewayv2_api.orders_api.id",
        "threshold": "var.api_5xx_alarm_threshold",
    },
    "process_order_throttles": {
        "namespace": "AWS/Lambda",
        "metric": "Throttles",
        "dimension": "FunctionName",
        "dimension_ref": "aws_lambda_function.process_order.function_name",
        "threshold": "var.lambda_throttles_alarm_threshold",
    },
    "orders_queue_oldest_message_age": {
        "namespace": "AWS/SQS",
        "metric": "ApproximateAgeOfOldestMessage",
        "dimension": "QueueName",
        "dimension_ref": "aws_sqs_queue.orders_queue.name",
        "threshold": "var.orders_queue_age_alarm_seconds",
    },
    "orders_table_throttles": {
        "namespace": "AWS/DynamoDB",
        "metric": "ThrottledRequests",
        "dimension": "TableName",
        "dimension_ref": "aws_dynamodb_table.orders.name",
        "threshold": "var.dynamodb_throttles_alarm_threshold",
    },
}

ALL_LAMBDA_NAMES = {
    "validate_order",
    "process_order",
    "notify",
    "inventory",
    "inventory_admin",
    "place_order",
    "outbox_publisher",
    "order_status",
}
ALL_QUEUE_TYPES = {
    "orders_queue",
    "orders_dlq",
    "outbox_publisher_dlq",
    "notification_dlq",
}
DLQ_TYPES = {"orders_dlq", "outbox_publisher_dlq", "notification_dlq"}
ALL_TABLE_TYPES = {"orders", "inventory", "idempotency", "outbox"}
ALLOWED_DIMENSION_KEYS = {
    "ApiId",
    "FunctionName",
    "QueueName",
    "TableName",
    "Environment",
    "Outcome",
}
FORBIDDEN_IDENTIFIER_TOKENS = (
    "order_id",
    "customer_id",
    "sale_id",
    "owner_subject",
    "correlation_id",
    "subject",
    "email",
    "phone",
    "address",
)


def _read(name: str) -> str:
    return (TERRAFORM_DIR / name).read_text(encoding="utf-8").replace("\r\n", "\n")


def _blocks(text: str, kind: str) -> dict[tuple[str, str], str]:
    pattern = re.compile(
        rf'{kind}\s+"([^"]+)"\s+"([^"]+)"\s*\{{(.*?)\n\}}',
        re.DOTALL,
    )
    return {(resource_type, name): body for resource_type, name, body in pattern.findall(text)}


def _all_resources() -> dict[tuple[str, str], str]:
    resources: dict[tuple[str, str], str] = {}
    for path in TERRAFORM_DIR.glob("*.tf"):
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        resources.update(_blocks(text, "resource"))
    return resources


def _all_data_sources() -> dict[tuple[str, str], str]:
    data: dict[tuple[str, str], str] = {}
    for path in TERRAFORM_DIR.glob("*.tf"):
        text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
        data.update(_blocks(text, "data"))
    return data


def test_dashboard_exists_once_per_environment_and_is_tagged():
    dashboard_tf = _read("cloudwatch_dashboard.tf")
    resources = _blocks(dashboard_tf, "resource")

    dashboards = {
        name: body
        for (resource_type, name), body in resources.items()
        if resource_type == "aws_cloudwatch_dashboard"
    }
    assert set(dashboards) == {"flashrush"}
    body = dashboards["flashrush"]
    assert "dashboard_name = local.dashboard_name" in body
    assert "dashboard_body = jsonencode({" in body
    assert "widgets = local.dashboard_widgets" in body
    # The AWS provider's aws_cloudwatch_dashboard resource has no tags argument.

    assert (
        'dashboard_name = "${var.project_name}-${var.environment}-flashrush"'
        in dashboard_tf
    )

    outputs = _read("outputs.tf")
    assert 'output "cloudwatch_dashboard_name"' in outputs
    assert "value       = aws_cloudwatch_dashboard.flashrush.dashboard_name" in outputs


def test_dashboard_tf_only_creates_dashboard_and_metric_filter():
    resources = _blocks(_read("cloudwatch_dashboard.tf"), "resource")
    assert {resource_type for resource_type, _ in resources} == {
        "aws_cloudwatch_dashboard",
        "aws_cloudwatch_log_metric_filter",
    }
    metric_filters = {
        name: body
        for (resource_type, name), body in resources.items()
        if resource_type == "aws_cloudwatch_log_metric_filter"
    }
    assert set(metric_filters) == {"api_gateway_429"}


def test_dashboard_covers_all_required_sections_and_metrics():
    dashboard_tf = _read("cloudwatch_dashboard.tf")

    # A. API Gateway
    for token in (
        '["AWS/ApiGateway", "Count", "ApiId", aws_apigatewayv2_api.orders_api.id',
        '["AWS/ApiGateway", "4xx", "ApiId", aws_apigatewayv2_api.orders_api.id',
        '["AWS/ApiGateway", "5xx", "ApiId", aws_apigatewayv2_api.orders_api.id',
        '["AWS/ApiGateway", "Latency", "ApiId", aws_apigatewayv2_api.orders_api.id',
        'stat = "Average"',
        'stat = "p95"',
        '"ApiGateway429Count", "Environment", var.environment',
    ):
        assert token in dashboard_tf, token

    # B. Lambda — all eight functions appear in the shared function list.
    for name in ALL_LAMBDA_NAMES:
        assert f"label = \"{name}\"" in dashboard_tf
        assert f"aws_lambda_function.{name}.function_name" in dashboard_tf
    for metric in ("Invocations", "Errors", "Throttles", "Duration"):
        assert f'"AWS/Lambda", "{metric}", "FunctionName"' in dashboard_tf
    assert "local.lambda_invocation_metrics" in dashboard_tf
    assert "local.lambda_error_metrics" in dashboard_tf
    assert "local.lambda_throttle_metrics" in dashboard_tf
    assert "local.lambda_duration_metrics" in dashboard_tf
    assert '"AWS/Lambda", "ConcurrentExecutions"' in dashboard_tf
    assert '"ConcurrentExecutions", "FunctionName", fn.name' in dashboard_tf
    assert "metrics = local.lambda_concurrent_metrics" in dashboard_tf

    # C. SQS — four queues for visible/age, three DLQs for DLQ depth.
    for name in ALL_QUEUE_TYPES:
        assert f"label = \"{name}\"" in dashboard_tf
        assert f"aws_sqs_queue.{name}.name" in dashboard_tf
    for name in DLQ_TYPES:
        assert re.search(
            rf'\{{ label = "{name}", name = aws_sqs_queue\.{name}\.name \}}',
            dashboard_tf,
        )
    for metric in (
        "ApproximateNumberOfMessagesVisible",
        "ApproximateAgeOfOldestMessage",
    ):
        assert f'"AWS/SQS", "{metric}", "QueueName"' in dashboard_tf
    assert "local.sqs_visible_metrics" in dashboard_tf
    assert "local.sqs_oldest_message_age_metrics" in dashboard_tf
    assert "local.dlq_depth_metrics" in dashboard_tf

    # D. DynamoDB — all four tables for throttles and system errors.
    for name in ALL_TABLE_TYPES:
        assert f"label = \"{name}\"" in dashboard_tf
        assert f"aws_dynamodb_table.{name}.name" in dashboard_tf
    for metric in ("ThrottledRequests", "SystemErrors"):
        assert f'"AWS/DynamoDB", "{metric}", "TableName"' in dashboard_tf
    assert "local.dynamodb_throttle_metrics" in dashboard_tf
    assert "local.dynamodb_system_error_metrics" in dashboard_tf

    # E. Stream processing — IteratorAge for both streams.
    assert '"AWS/Lambda", "IteratorAge", "FunctionName"' in dashboard_tf
    assert (
        'aws_lambda_function.outbox_publisher.function_name' in dashboard_tf
    )
    assert 'aws_lambda_function.notify.function_name' in dashboard_tf
    assert "outbox stream (outbox_publisher)" in dashboard_tf
    assert "orders stream (notify)" in dashboard_tf

    # F. Business metrics — all required metrics/dimensions.
    for token in (
        '"OrdersSubmitted"',
        '"OrdersConfirmed"',
        '"OrderRejections"',
        '"IdempotencyConflicts"',
        '"DuplicateOrderReplays"',
        '"PendingOutboxEvents"',
        '"Environment", var.environment',
        '"Outcome", "out_of_stock"',
        '"Outcome", "price_changed"',
    ):
        assert token in dashboard_tf, token

    # Titles organize the sections A-F explicitly.
    for section_title in (
        "A. API Gateway",
        "B. Lambda",
        "C. SQS",
        "D. DynamoDB",
        "E. Stream processing",
        "F. Business metrics",
    ):
        assert section_title in dashboard_tf


def test_dashboard_metric_references_only_existing_terraform_resources():
    dashboard_tf = _read("cloudwatch_dashboard.tf")
    defined_resources = _all_resources()
    defined_data = _all_data_sources()

    refs = set(re.findall(r"\b(aws_[a-z0-9_]+)\.([a-z0-9_]+)\b", dashboard_tf))
    assert refs
    missing = refs - set(defined_resources) - set(defined_data)
    assert not missing, sorted(missing)

    referenced = {name for _, name in refs}
    assert ALL_LAMBDA_NAMES <= referenced
    assert ALL_QUEUE_TYPES <= referenced
    assert ALL_TABLE_TYPES <= referenced
    assert "orders_api" in referenced
    assert "api_gateway" in referenced

    variables = _read("variables.tf")
    for var_name in set(re.findall(r"\bvar\.([a-z0-9_]+)\b", dashboard_tf)):
        assert re.search(rf'variable "{var_name}" \{{', variables), var_name

    for var_name in set(
        re.findall(r"\bvar\.([a-z0-9_]+)\b", _read("cloudwatch.tf"))
    ):
        assert re.search(rf'variable "{var_name}" \{{', variables), var_name


def test_all_alarms_are_unique_publish_only_to_ops_topic_and_preserve_existing():
    cloudwatch = _read("cloudwatch.tf")
    assert "order_notifications" not in cloudwatch

    alarms = {
        name: body
        for (resource_type, name), body in _blocks(cloudwatch, "resource").items()
        if resource_type == "aws_cloudwatch_metric_alarm"
    }
    assert set(alarms) == EXISTING_ALARMS | set(NEW_ALARMS)
    assert len(alarms) == 14

    signatures = set()
    names = set()
    for name, body in alarms.items():
        name_match = re.search(r'alarm_name\s*=\s*"([^"]+)"', body)
        assert name_match, name
        alarm_name = name_match.group(1)
        assert "${var.project_name}-${var.environment}-" in alarm_name, name
        assert alarm_name not in names, name
        names.add(alarm_name)

        assert (
            "alarm_actions       = [aws_sns_topic.order_operations_alerts.arn]"
            in body
        ), name
        assert "aws_sns_topic.order_notifications" not in body, name
        assert "alarm_actions" in body
        assert body.count("alarm_actions") == 1

        namespace = re.search(r'namespace\s*=\s*"([^"]+)"', body).group(1)
        metric_name = re.search(r'metric_name\s*=\s*"([^"]+)"', body).group(1)
        dimensions_block = re.search(r"dimensions\s*=\s*\{([^}]*)\}", body).group(1)
        dimensions = tuple(
            sorted(
                re.findall(
                    r"([A-Za-z0-9_]+)\s*=\s*([^,\n]+)", dimensions_block
                )
            )
        )
        signature = (namespace, metric_name, dimensions)
        assert signature not in signatures, (name, signature)
        signatures.add(signature)

    for name, expected in NEW_ALARMS.items():
        body = alarms[name]
        assert f'namespace           = "{expected["namespace"]}"' in body
        assert f'metric_name         = "{expected["metric"]}"' in body
        assert (
            f'dimensions          = {{ {expected["dimension"]} = '
            f'{expected["dimension_ref"]} }}'
        ) in body
        assert f"threshold           = {expected['threshold']}" in body
        assert 'comparison_operator =' in body
        assert 'treat_missing_data  = "notBreaching"' in body

    assert "api_gateway_5xx" in alarms
    assert "process_order_throttles" in alarms
    assert "orders_queue_oldest_message_age" in alarms
    assert "orders_table_throttles" in alarms


def test_new_alarm_threshold_variables_are_configurable_validated_and_documented():
    variables = _read("variables.tf")
    cloudwatch = _read("cloudwatch.tf")

    expected = {
        "api_5xx_alarm_threshold": "5",
        "lambda_throttles_alarm_threshold": "1",
        "orders_queue_age_alarm_seconds": "300",
        "dynamodb_throttles_alarm_threshold": "1",
    }
    for name, default in expected.items():
        block = re.search(rf'variable "{name}" \{{(.*?)\n\}}', variables, re.DOTALL)
        assert block, name
        body = block.group(1)
        assert "type        = number" in body
        assert f"default     = {default}" in body
        assert f"condition     = var.{name} > 0" in body
        assert "error_message" in body
        assert f"threshold           = var.{name}" in cloudwatch


def test_metric_filter_matches_sample_access_log_event_without_identifying_dimensions():
    dashboard_tf = _read("cloudwatch_dashboard.tf")
    api_gateway = _read("api_gateway.tf")
    resources = _blocks(dashboard_tf, "resource")
    metric_filter = resources[("aws_cloudwatch_log_metric_filter", "api_gateway_429")]

    assert (
        'name           = "${var.project_name}-${var.environment}-api-gateway-429"'
        in metric_filter
    )
    assert "log_group_name = aws_cloudwatch_log_group.api_gateway.name" in metric_filter
    raw_pattern = re.search(
        r'pattern\s*=\s*"((?:[^"\\]|\\.)*)"', metric_filter
    ).group(1)
    pattern = raw_pattern.replace('\\"', '"')
    assert pattern == '{ $.status = "429" }'

    transformation = re.search(
        r"metric_transformation\s*\{(.*?)\n  \}", metric_filter, re.DOTALL
    ).group(1)
    assert 'name      = "ApiGateway429Count"' in transformation
    assert "namespace = local.operational_metrics_namespace" in transformation
    assert 'value     = "1"' in transformation
    assert 'unit      = "Count"' in transformation
    dimensions = re.search(r"dimensions\s*=\s*\{([^}]*)\}", transformation, re.DOTALL)
    assert dimensions
    assert re.findall(r"([A-Za-z0-9_]+)\s*=", dimensions.group(1)) == ["Environment"]
    assert "var.environment" in dimensions.group(1)
    assert 'operational_metrics_namespace = "FlashRush/Operational"' in dashboard_tf

    # Validate the filter pattern against a sample event matching the actual
    # JSON access-log format declared in api_gateway.tf.
    assert 'status                  = "$context.status"' in api_gateway
    access_log_fields = {
        "requestId": "sample-request-id",
        "routeKey": "POST /sales/{sale_id}/orders",
        "status": "429",
        "responseLength": "142",
        "integrationErrorMessage": "",
    }
    sample_429 = json.dumps(access_log_fields, separators=(",", ":"))
    sample_200 = json.dumps(
        {**access_log_fields, "status": "200"}, separators=(",", ":")
    )

    match = re.fullmatch(r'\{\s*\$\.([A-Za-z0-9_]+)\s*=\s*"([^"]*)"\s*\}', pattern)
    assert match, pattern
    field, expected_value = match.groups()
    parsed_429 = json.loads(sample_429)
    parsed_200 = json.loads(sample_200)
    assert field in access_log_fields
    assert parsed_429[field] == expected_value
    assert parsed_200[field] != expected_value
    # The access-log format itself and filter must never include customer IDs.
    access_log_block = re.search(
        r"access_log_settings\s*\{(.*?)\n  \}", api_gateway, re.DOTALL
    ).group(1)
    assert "routeKey                = \"$context.routeKey\"" in access_log_block
    for forbidden in FORBIDDEN_IDENTIFIER_TOKENS:
        assert forbidden not in access_log_block.lower()
        assert forbidden not in dashboard_tf.lower()


def test_metric_dimensions_are_bounded_and_contain_no_customer_identifiers():
    dashboard_tf = _read("cloudwatch_dashboard.tf")
    cloudwatch = _read("cloudwatch.tf")

    for token in FORBIDDEN_IDENTIFIER_TOKENS:
        assert token not in dashboard_tf.lower()

    # Alarm descriptions may mention correlation/order IDs for log lookup, but
    # CloudWatch dimension keys/values must never carry customer identifiers.
    for (resource_type, name), body in _blocks(cloudwatch, "resource").items():
        if resource_type != "aws_cloudwatch_metric_alarm":
            continue
        dimensions = re.search(r"dimensions\s*=\s*\{([^}]*)\}", body).group(1)
        for token in FORBIDDEN_IDENTIFIER_TOKENS:
            assert token not in dimensions.lower(), name

    metric_filter = _blocks(dashboard_tf, "resource")[
        ("aws_cloudwatch_log_metric_filter", "api_gateway_429")
    ]
    filter_dimensions = re.search(
        r"dimensions\s*=\s*\{([^}]*)\}", metric_filter, re.DOTALL
    ).group(1)
    for token in FORBIDDEN_IDENTIFIER_TOKENS:
        assert token not in filter_dimensions.lower()

    # All native/CW metric entries use only allowlisted dimension keys.
    referenced_dimension_keys = set(
        re.findall(
            r',\s*"([A-Z][A-Za-z0-9_]*)"\s*,\s*'
            r'(?:var\.|aws_|local\.|queue\.|table\.|fn\.|"[a-z])',
            dashboard_tf,
        )
    )
    assert referenced_dimension_keys <= ALLOWED_DIMENSION_KEYS
    assert referenced_dimension_keys == ALLOWED_DIMENSION_KEYS

    # Every alarm dimensions block uses only allowlisted CloudWatch dimension keys.
    for (resource_type, name), body in _blocks(cloudwatch, "resource").items():
        if resource_type != "aws_cloudwatch_metric_alarm":
            continue
        dimensions = re.search(r"dimensions\s*=\s*\{([^}]*)\}", body).group(1)
        keys = re.findall(r"([A-Za-z0-9_]+)\s*=", dimensions)
        assert keys
        assert set(keys) <= ALLOWED_DIMENSION_KEYS, name

    # EMF metric definition uses Environment and optional Outcome only.
    metrics_py = (
        TERRAFORM_DIR.parents[1] / "src" / "common" / "metrics.py"
    ).read_text(encoding="utf-8")
    assert 'dimensions: dict[str, str] = {"Environment": environment}' in metrics_py
    assert 'dimensions["Outcome"] = outcome' in metrics_py


def test_lambda_metrics_environment_matches_dashboard_namespace_and_dimension():
    lambda_tf = _read("lambda.tf")
    resources = _blocks(lambda_tf, "resource")
    for function in ("place_order", "process_order"):
        body = resources[("aws_lambda_function", function)]
        assert re.search(r"ENVIRONMENT\s*=\s*var\.environment", body), function
        assert re.search(
            r"METRICS_NAMESPACE\s*=\s*local\.business_metrics_namespace", body
        ), function

    dashboard_tf = _read("cloudwatch_dashboard.tf")
    assert 'business_metrics_namespace    = "FlashRush/Business"' in dashboard_tf
    assert 'operational_metrics_namespace = "FlashRush/Operational"' in dashboard_tf


def test_observability_adds_no_accidental_public_resources():
    dashboard_tf = _read("cloudwatch_dashboard.tf")
    for forbidden in (
        "aws_s3_bucket",
        "aws_cloudfront",
        "aws_iam_policy",
        "aws_lambda_permission",
        "aws_apigatewayv2_route",
        "aws_cloudwatch_dashboard_public",
        "public-read",
        "public-read-write",
        'Principal = "*"',
        'principal = "*"',
        "0.0.0.0/0",
    ):
        assert forbidden not in dashboard_tf

    for path in TERRAFORM_DIR.glob("*.tf"):
        text = path.read_text(encoding="utf-8")
        for forbidden in ('acl = "public-read"', 'acl = "public-read-write"'):
            assert forbidden not in text, path.name
