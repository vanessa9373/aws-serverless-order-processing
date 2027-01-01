variable "expected_aws_account_id" {
  description = "Expected 12-digit AWS account ID for deployment. Required so the AWS provider fails validation rather than silently targeting a different account; never commit a real account ID."
  type        = string

  validation {
    condition     = can(regex("^[0-9]{12}$", var.expected_aws_account_id))
    error_message = "expected_aws_account_id must be a 12-digit AWS account ID."
  }
}

variable "aws_region" {
  description = "AWS region to deploy into. Defaults to us-east-1; set explicitly in deployment config and confirm before apply. ap-south-1 is only a cost-model assumption, not the default."
  type        = string
  default     = "us-east-1"

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]$", var.aws_region))
    error_message = "aws_region must be an AWS region name such as us-east-1."
  }
}

variable "project_name" {
  description = "Prefix applied to every resource name"
  type        = string
  default     = "order-processing"
}

variable "environment" {
  description = "Deployment environment (dev/staging/production) — used in resource naming, the Environment tag, and environment-specific backend state keys"
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "staging", "production"], var.environment)
    error_message = "environment must be one of dev, staging, or production."
  }
}

variable "sqs_max_receive_count" {
  description = "Number of delivery attempts before a message moves to the DLQ"
  type        = number
  default     = 3
}

variable "sqs_visibility_timeout_seconds" {
  description = "Must be >= 95s for process_order (6x its 15s timeout + 5s batch window), per AWS SQS+Lambda guidance"
  type        = number
  default     = 120
}

variable "lambda_timeout_seconds" {
  type    = number
  default = 15
}

variable "lambda_memory_mb" {
  type    = number
  default = 256
}

variable "alarm_notification_email" {
  description = "Optional email subscribed to the dedicated order-operations-alerts SNS topic. Left unset by default: when empty, no email subscription is created and operational alarms publish only to the SNS topic with no email recipient (no alert delivery is claimed). AWS email subscriptions require manual confirmation via the link AWS sends before delivery begins."
  type        = string
  default     = ""
}

variable "api_throttle_rate_limit" {
  description = "Steady-state request rate limit per HTTP API route (requests/second)"
  type        = number
  default     = 50

  validation {
    condition     = var.api_throttle_rate_limit > 0
    error_message = "api_throttle_rate_limit must be greater than 0."
  }
}

variable "api_throttle_burst_limit" {
  description = "Burst request limit per HTTP API route"
  type        = number
  default     = 100

  validation {
    condition     = var.api_throttle_burst_limit > 0
    error_message = "api_throttle_burst_limit must be greater than 0."
  }
}

variable "api_5xx_alarm_threshold" {
  description = "API Gateway 5xx response count over one 5-minute period before alarming"
  type        = number
  default     = 5

  validation {
    condition     = var.api_5xx_alarm_threshold > 0
    error_message = "api_5xx_alarm_threshold must be greater than 0."
  }
}

variable "lambda_throttles_alarm_threshold" {
  description = "Lambda throttle count over one 5-minute period before alarming (process_order)"
  type        = number
  default     = 1

  validation {
    condition     = var.lambda_throttles_alarm_threshold > 0
    error_message = "lambda_throttles_alarm_threshold must be greater than 0."
  }
}

variable "orders_queue_age_alarm_seconds" {
  description = "Maximum ApproximateAgeOfOldestMessage in seconds for orders_queue before alarming"
  type        = number
  default     = 300

  validation {
    condition     = var.orders_queue_age_alarm_seconds > 0
    error_message = "orders_queue_age_alarm_seconds must be greater than 0."
  }
}

variable "dynamodb_throttles_alarm_threshold" {
  description = "DynamoDB throttled request count over one 5-minute period before alarming (orders table)"
  type        = number
  default     = 1

  validation {
    condition     = var.dynamodb_throttles_alarm_threshold > 0
    error_message = "dynamodb_throttles_alarm_threshold must be greater than 0."
  }
}

variable "cognito_resource_server_identifier" {
  description = "Cognito resource server identifier; tokens carry custom scopes as <identifier>/<scope_name>"
  type        = string
  default     = "flashrush-api"
}

variable "cognito_callback_url" {
  description = "OAuth callback URL allowed for the public Cognito app client. The localhost default is a development placeholder; set an HTTPS callback before non-local deployment."
  type        = string
  default     = "http://localhost:3000/callback"
}

variable "tags" {
  description = "Project tags applied to resources. The provider adds Environment via default_tags for cost allocation."
  type        = map(string)
  default = {
    Project   = "aws-serverless-order-processing"
    ManagedBy = "terraform"
  }
}
