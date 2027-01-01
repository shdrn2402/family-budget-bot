variable "aws_region" {
  type        = string
  description = "AWS region to deploy resources in"
  default     = "eu-central-1"
}

variable "project_name" {
  type        = string
  description = "Project name for tagging and naming resources"
  default     = "family-budget"
}

variable "environment" {
  type        = string
  description = "Deployment environment (e.g. dev, prod)"
}

variable "noncurrent_version_retention_days" {
  type        = number
  description = "Days a replaced or deleted object version stays restorable in the landing bucket; statements are kept forever"
  default     = 90
}

variable "log_retention_days" {
  type        = number
  description = "Days to retain logs in CloudWatch"
  default     = 30
}

variable "card_owners" {
  type        = map(list(string))
  description = "Card owner name -> last 4 digits of their cards; new cards go to the end of the list"
  sensitive   = true
}

variable "neon_database_url" {
  type        = string
  description = "Connection string of the Neon database"
  sensitive   = true
}

variable "bot_timezone" {
  type        = string
  description = "Timezone of the dates that the bot saves and shows"
  default     = "Asia/Jerusalem"
}

variable "backup_schedule" {
  type        = string
  description = "When the bot's data is copied to S3 (EventBridge schedule, UTC)"
  default     = "cron(0 1 * * ? *)"
}

variable "dbt_schedule" {
  type        = string
  description = "When dbt runs at night (EventBridge Scheduler, UTC); right after backup_schedule, change them together"
  default     = "cron(2 1 * * ? *)"
}
