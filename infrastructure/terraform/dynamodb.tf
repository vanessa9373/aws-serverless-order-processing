resource "aws_dynamodb_table" "orders" {
  # checkov:skip=CKV_AWS_119: server_side_encryption below uses the AWS-owned
  # default key; a customer-managed CMK is optional defense-in-depth (adds
  # key-policy/rotation management) not justified for this project's threat
  # model — see docs/security.md.
  name                        = "${var.project_name}-${var.environment}-orders"
  billing_mode                = "PAY_PER_REQUEST" # unpredictable order volume; avoids provisioning/throttling tuning
  deletion_protection_enabled = true
  hash_key                    = "order_id"

  attribute {
    name = "order_id"
    type = "S"
  }

  # Non-key attributes maintained by handlers include sale_id, customer_id
  # (verified JWT subject), owner_subject (verified JWT subject used for
  # owner-only status reads), items, total, status, correlation_id,
  # request_hash, idempotency_key, and timestamps. Legacy unowned orders have
  # no owner_subject and are never publicly retrievable.

  stream_enabled   = true
  stream_view_type = "NEW_AND_OLD_IMAGES" # notify needs old/new status for queued -> confirmed transitions

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_table" "inventory" {
  # checkov:skip=CKV_AWS_119: server_side_encryption below uses the AWS-owned
  # default key; a customer-managed CMK is optional defense-in-depth (adds
  # key-policy/rotation management) not justified for this project's threat
  # model — see docs/security.md.
  name                        = "${var.project_name}-${var.environment}-inventory"
  billing_mode                = "PAY_PER_REQUEST"
  deletion_protection_enabled = true
  hash_key                    = "sale_id"
  range_key                   = "sku"

  attribute {
    name = "sale_id"
    type = "S"
  }

  attribute {
    name = "sku"
    type = "S"
  }

  # Non-key attributes maintained by handlers: total_stock, available,
  # reserved, unit_price, updated_at.

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_table" "idempotency" {
  # checkov:skip=CKV_AWS_119: server_side_encryption below uses the AWS-owned
  # default key; a customer-managed CMK is optional defense-in-depth (adds
  # key-policy/rotation management) not justified for this project's threat
  # model — see docs/security.md.
  name                        = "${var.project_name}-${var.environment}-idempotency"
  billing_mode                = "PAY_PER_REQUEST"
  deletion_protection_enabled = true
  hash_key                    = "sale_id"
  range_key                   = "idempotency_key"

  attribute {
    name = "sale_id"
    type = "S"
  }

  attribute {
    name = "idempotency_key"
    type = "S"
  }

  # The range key idempotency_key is a deterministic collision-safe derived
  # value: "v1:<sha256>" of canonical (sale_id, verified owner_subject,
  # client_idempotency_key). Records additionally store owner_subject,
  # client_idempotency_key, order_id, request_hash, created_at, and
  # expires_at so one customer's Idempotency-Key cannot collide with another
  # customer's. TTL remains 24h (expires_at) and TTL deletion is best-effort:
  # handlers must still treat records as existing until DynamoDB removes them.
  ttl {
    attribute_name = "expires_at"
    enabled        = true
  }

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_dynamodb_table" "outbox" {
  # checkov:skip=CKV_AWS_119: server_side_encryption below uses the AWS-owned
  # default key; a customer-managed CMK is optional defense-in-depth (adds
  # key-policy/rotation management) not justified for this project's threat
  # model — see docs/security.md.
  name                        = "${var.project_name}-${var.environment}-outbox"
  billing_mode                = "PAY_PER_REQUEST"
  deletion_protection_enabled = true
  hash_key                    = "outbox_id"

  attribute {
    name = "outbox_id"
    type = "S"
  }

  # Non-key attributes: order_id, sale_id, event_type, payload, status,
  # created_at, published_at.
  stream_enabled   = true
  stream_view_type = "NEW_IMAGE"

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = var.tags

  lifecycle {
    prevent_destroy = true
  }
}
