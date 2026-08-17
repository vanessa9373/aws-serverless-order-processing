resource "aws_dynamodb_table" "orders" {
  # checkov:skip=CKV_AWS_119: server_side_encryption below uses the AWS-owned
  # default key; a customer-managed CMK is optional defense-in-depth (adds
  # key-policy/rotation management) not justified for this project's threat
  # model — see docs/security.md.
  name         = "${var.project_name}-${var.environment}-orders"
  billing_mode = "PAY_PER_REQUEST" # unpredictable order volume; avoids provisioning/throttling tuning
  hash_key     = "order_id"

  attribute {
    name = "order_id"
    type = "S"
  }

  stream_enabled   = true
  stream_view_type = "NEW_IMAGE" # notify only needs the new item, not before/after diffs

  server_side_encryption {
    enabled = true
  }

  point_in_time_recovery {
    enabled = true
  }

  tags = var.tags
}
