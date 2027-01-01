output "state_bucket_name" {
  description = "Name of the protected S3 bucket for Terraform remote state (not yet created)."
  value       = aws_s3_bucket.terraform_state.bucket
}

output "state_bucket_arn" {
  description = "ARN of the protected S3 bucket for Terraform remote state (not yet created)."
  value       = aws_s3_bucket.terraform_state.arn
}

output "state_object_prefix" {
  description = "Prefix under which environment-specific Terraform state keys must be stored."
  value       = "${local.state_key_prefix}/"
}

output "state_keys" {
  description = "Expected environment-specific Terraform state keys; the backend.hcl key and the application environment variable must match the same entry."
  value = {
    for env in var.environments : env => "${local.state_key_prefix}/${env}/terraform.tfstate"
  }
}

output "terraform_state_access_policy_arns" {
  description = "Map of environment to ARN of that environment's least-privilege state-access IAM policy (state object read/write without delete, lock object read/write/delete, exact-prefix ListBucket). Attach only the target environment's policy to its approved deployment principal."
  value = {
    for env, policy in aws_iam_policy.terraform_state_access : env => policy.arn
  }
}
