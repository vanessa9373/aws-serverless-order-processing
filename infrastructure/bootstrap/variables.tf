variable "expected_aws_account_id" {
  description = "Expected 12-digit AWS account ID for the state bootstrap configuration. Required: the provider refuses to operate in any other account."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_aws_account_id))
    error_message = "expected_aws_account_id must be a 12-digit AWS account ID."
  }
}

variable "aws_region" {
  description = "AWS region for the Terraform state bucket. Defaults to us-east-1, matching the application configuration; set explicitly to the same region used for application state."
  type        = string
  default     = "us-east-1"

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.aws_region))
    error_message = "aws_region must be an AWS region name such as us-east-1."
  }
}

variable "project_name" {
  description = "Project prefix for bootstrap resource names."
  type        = string
  default     = "order-processing"
}

variable "state_bucket_name" {
  description = "Globally unique S3 bucket name for Terraform remote state. Required so no account-specific bucket name is embedded in source."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.state_bucket_name))
    error_message = "state_bucket_name must be a valid 3-63 character lowercase S3 bucket name."
  }
}

variable "state_key_prefix" {
  description = "Bucket prefix reserved for Terraform state objects. Environment-specific state keys must live beneath this prefix (for example flashrush/dev/terraform.tfstate)."
  type        = string
  default     = "flashrush"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9/_-]*[a-z0-9]$", var.state_key_prefix))
    error_message = "state_key_prefix must contain only lowercase letters, digits, hyphens, underscores, or slashes, and must not start or end with a slash."
  }
}

variable "environments" {
  description = "Deployment environments that receive separate least-privilege state-access IAM policies and expected state keys. Each environment's exact state and .tflock lock objects live under <state_key_prefix>/<environment>/; only dev, staging, and production are valid."
  type        = set(string)
  default     = ["dev", "staging", "production"]

  validation {
    condition = (
      length(var.environments) > 0 &&
      alltrue([for env in var.environments : contains(["dev", "staging", "production"], env)])
    )
    error_message = "environments must be a non-empty set drawn from dev, staging, and production."
  }
}
