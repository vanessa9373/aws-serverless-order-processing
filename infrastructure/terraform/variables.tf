variable "aws_region" {
  description = "AWS region to deploy into"
  type        = string
  default     = "us-east-1"
}

variable "project_name" {
  description = "Prefix applied to every resource name"
  type        = string
  default     = "order-processing"
}

variable "environment" {
  description = "Deployment environment (dev/staging/production) — used in resource naming and tags"
  type        = string
  default     = "dev"
}

variable "sqs_max_receive_count" {
  description = "Number of delivery attempts before a message moves to the DLQ"
  type        = number
  default     = 3
}

variable "sqs_visibility_timeout_seconds" {
  description = "Must be >= the process_order Lambda's timeout, per AWS's own SQS+Lambda guidance"
  type        = number
  default     = 30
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
  description = "Email subscribed to the ops alarm topic. Left unset by default — no notification email is committed to this repo."
  type        = string
  default     = ""
}

variable "tags" {
  type = map(string)
  default = {
    Project   = "aws-serverless-order-processing"
    ManagedBy = "terraform"
  }
}
