terraform {
  required_version = ">= 1.11.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

# The bootstrap configuration intentionally has no remote backend. It creates
# the protected state bucket that the application configuration will use.
# Its own local state must be protected and never committed; no migration of
# bootstrap state is performed by this repository.
provider "aws" {
  region = var.aws_region

  # Require an explicit account ID so a misconfigured AWS profile cannot
  # create or modify the state bucket in the wrong account.
  allowed_account_ids = [var.expected_aws_account_id]

  default_tags {
    tags = {
      Project   = var.project_name
      ManagedBy = "terraform"
      Purpose   = "terraform-state"
    }
  }
}
