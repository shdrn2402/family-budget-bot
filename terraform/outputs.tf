output "loader_access_key_id" {
  description = "AWS Access Key ID for data ingestion"
  value       = aws_iam_access_key.data_loader_keys.id
}

output "loader_secret_access_key" {
  description = "AWS Secret Access Key for data ingestion"
  value       = aws_iam_access_key.data_loader_keys.secret
  sensitive   = true
}

output "s3_bucket_name" {
  description = "S3 bucket name for data landing zone"
  value       = aws_s3_bucket.data_landing_zone.bucket
}

output "github_lambda_deploy_role_arn" {
  description = "Role for the AWS_LAMBDA_DEPLOY_ROLE_ARN secret of the GitHub repository"
  value       = aws_iam_role.github_lambda_deploy.arn
  sensitive   = true
}

output "bot_function_name" {
  description = "Function of the bot; a direct call manages the webhook (README)"
  value       = aws_lambda_function.bot.function_name
}

output "bot_webhook_url" {
  description = "Address for the Telegram webhook"
  value       = aws_lambda_function_url.bot.function_url
}

output "batch_job_queue_name" {
  description = "Queue to submit AWS Batch jobs to"
  value       = aws_batch_job_queue.dbt.name
}

output "batch_job_definition_name" {
  description = "Job definition that runs dbt build for prod"
  value       = aws_batch_job_definition.dbt.name
}
