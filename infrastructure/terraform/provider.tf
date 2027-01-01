terraform {
  required_version = ">= 1.11.0"

  # Partial S3 remote backend. Bucket, key, and region are supplied at init
  # time from an untracked local backend config (see backend.hcl.example) so
  # no account-specific bucket name or environment key is committed.
  #
  # - encrypt = true: S3 server-side encryption for state objects
  # - use_lockfile = true: Terraform S3-native state locking (no DynamoDB table)
  backend "s3" {
    encrypt      = true
    use_lockfile = true
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }
}

provider "aws" {
  region = var.aws_region

  # Fail provider validation rather than silently targeting the wrong AWS
  # account. The expected account ID is a required, caller-supplied variable;
  # no account ID is committed to this repository.
  allowed_account_ids = [var.expected_aws_account_id]

  # Filesystem/archive resources and provider default tags apply the
  # environment to every taggable resource for cost allocation.
  default_tags {
    tags = {
      Environment = var.environment
    }
  }
}
