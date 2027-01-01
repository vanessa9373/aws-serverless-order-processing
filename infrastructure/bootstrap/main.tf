locals {
  state_key_prefix = trim(var.state_key_prefix, "/")
  bucket_arn       = aws_s3_bucket.terraform_state.arn
}

# Isolated, protected S3 bucket for Terraform remote state. This bootstrap
# configuration is offline-validated only and is not applied by this phase.
resource "aws_s3_bucket" "terraform_state" {
  # checkov:skip=CKV_AWS_18: S3 server access logging is not configured; state access is restricted by IAM and audited via CloudTrail data events when enabled by the account. A dedicated log bucket is an optional future hardening step (see docs/security.md).
  # checkov:skip=CKV_AWS_144: Cross-region replication is intentionally not configured; the state bucket is a single-region deployment and CRR would add a second bucket and transfer/storage costs without a documented RPO requirement.
  # checkov:skip=CKV_AWS_145: SSE-S3 (AES256) encrypts state at rest using the AWS-owned key; a customer-managed KMS CMK adds key-policy/rotation management and monthly key cost and is deliberately deferred (see docs/security.md).
  # checkov:skip=CKV2_AWS_62: S3 event notifications are not required for a Terraform state bucket; no event-driven consumer exists and configuring one would add unnecessary infrastructure.
  bucket        = var.state_bucket_name
  force_destroy = false

  tags = {
    Name    = var.state_bucket_name
    Purpose = "terraform-state"
  }

  # Strong protection against accidental bucket deletion. Intentional removal
  # requires a reviewed change that removes this lifecycle guard first.
  lifecycle {
    prevent_destroy = true
  }
}

resource "aws_s3_bucket_ownership_controls" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_public_access_block" "terraform_state" {
  bucket                  = aws_s3_bucket.terraform_state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

data "aws_iam_policy_document" "terraform_state_bucket" {
  statement {
    sid    = "DenyInsecureTransport"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions = ["s3:*"]

    resources = [
      local.bucket_arn,
      "${local.bucket_arn}/*",
    ]

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id
  policy = data.aws_iam_policy_document.terraform_state_bucket.json
}

resource "aws_s3_bucket_lifecycle_configuration" "terraform_state" {
  bucket = aws_s3_bucket.terraform_state.id

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # Keep recent state history available for recovery while eventually
  # expiring old noncurrent versions. Current state is never expired.
  rule {
    id     = "retain-recent-noncurrent-state-versions"
    status = "Enabled"

    filter {}

    noncurrent_version_expiration {
      noncurrent_days = 365
    }
  }
}

# One least-privilege policy per environment for a future Terraform execution
# role/user. Each policy separates the exact state object from its Terraform
# S3-native lock object (<state-key>.tflock):
# - ReadWriteStateObject: GetObject/PutObject on the exact state object, with
#   NO DeleteObject so the deployment principal cannot delete Terraform state.
# - ReadWriteDeleteStateLockObject: GetObject/PutObject/DeleteObject on the
#   exact lock object; DeleteObject is required to release the native lock.
# - ListStateEnvironmentPaths: ListBucket on the bucket (the only bucket-level
#   permission required by the Terraform S3 backend), restricted via
#   s3:prefix StringEquals to the exact state and lock paths for this
#   environment only.
# Attach only the target environment's policy to its approved deployment
# principal outside this bootstrap configuration after review.
data "aws_iam_policy_document" "terraform_state_access" {
  for_each = var.environments

  statement {
    sid    = "ReadWriteStateObject"
    effect = "Allow"

    actions = [
      "s3:GetObject",
      "s3:PutObject",
    ]

    resources = [
      "${local.bucket_arn}/${local.state_key_prefix}/${each.value}/terraform.tfstate",
    ]
  }

  statement {
    sid    = "ReadWriteDeleteStateLockObject"
    effect = "Allow"

    actions = [
      "s3:GetObject",
      "s3:PutObject",
      "s3:DeleteObject",
    ]

    resources = [
      "${local.bucket_arn}/${local.state_key_prefix}/${each.value}/terraform.tfstate.tflock",
    ]
  }

  statement {
    sid    = "ListStateEnvironmentPaths"
    effect = "Allow"

    actions = ["s3:ListBucket"]

    resources = [local.bucket_arn]

    condition {
      test     = "StringEquals"
      variable = "s3:prefix"
      values = [
        "${local.state_key_prefix}/${each.value}/terraform.tfstate",
        "${local.state_key_prefix}/${each.value}/terraform.tfstate.tflock",
      ]
    }
  }

}

resource "aws_iam_policy" "terraform_state_access" {
  for_each = var.environments

  name        = "${var.project_name}-${each.value}-terraform-state-access"
  description = "Least-privilege S3 access for ${each.value} Terraform state and lock objects under ${local.state_key_prefix}/${each.value}/"
  policy      = data.aws_iam_policy_document.terraform_state_access[each.value].json

  tags = {
    Environment = each.value
    Purpose     = "terraform-state"
  }
}
