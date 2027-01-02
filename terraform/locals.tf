locals {
  s3_landing_bucket_name           = "${var.project_name}-landing-zone-${var.environment}"
  iam_data_loader_name             = "${var.project_name}-data-loader-${var.environment}"
  iam_data_loader_policy           = "${var.project_name}-data-loader-policy-${var.environment}"
  iam_anonymize_statements_name    = "${var.project_name}-anonymize-statements-${var.environment}"
  iam_anonymize_statements_policy  = "${var.project_name}-anonymize-statements-policy-${var.environment}"
  lambda_anonymize_statements_name = "${var.project_name}-anonymize-statements-${var.environment}"

  iam_load_statements_name    = "${var.project_name}-load-statements-${var.environment}"
  iam_load_statements_policy  = "${var.project_name}-load-statements-policy-${var.environment}"
  lambda_load_statements_name = "${var.project_name}-load-statements-${var.environment}"

  iam_bot_name    = "${var.project_name}-bot-${var.environment}"
  iam_bot_policy  = "${var.project_name}-bot-policy-${var.environment}"
  lambda_bot_name = "${var.project_name}-bot-${var.environment}"

  iam_migrate_bot_name    = "${var.project_name}-migrate-bot-${var.environment}"
  iam_migrate_bot_policy  = "${var.project_name}-migrate-bot-policy-${var.environment}"
  lambda_migrate_bot_name = "${var.project_name}-migrate-bot-${var.environment}"

  iam_backup_bot_name            = "${var.project_name}-backup-bot-${var.environment}"
  iam_backup_bot_policy          = "${var.project_name}-backup-bot-policy-${var.environment}"
  lambda_backup_bot_name         = "${var.project_name}-backup-bot-${var.environment}"
  eventbridge_backup_bot_name    = "${var.project_name}-backup-bot-${var.environment}"
  metric_backup_bot_written_name = "${var.project_name}-backup-bot-written-${var.environment}"
  alarm_backup_bot_failed_name   = "${var.project_name}-backup-bot-failed-${var.environment}"
  alarm_backup_bot_missing_name  = "${var.project_name}-backup-bot-missing-${var.environment}"

  iam_alert_bot_name    = "${var.project_name}-alert-bot-${var.environment}"
  iam_alert_bot_policy  = "${var.project_name}-alert-bot-policy-${var.environment}"
  lambda_alert_bot_name = "${var.project_name}-alert-bot-${var.environment}"

  # The keys are in maintenance/backup.py.
  s3_backup_daily_prefix  = "backups/bot_daily"
  s3_backup_weekly_prefix = "backups/bot_weekly"
  s3_backup_manual_prefix = "backups/bot_manual"

  # The names are in bot/parameters.py and .github/scripts/deploy_bot.sh.
  ssm_bot_prefix = "/${var.project_name}/${var.environment}/bot"
  ssm_bot_parameter_arns = [
    for name in ["telegram-token", "allowed-user-ids"] :
    "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter${local.ssm_bot_prefix}/${name}"
  ]

  iam_github_lambda_deploy_name   = "${var.project_name}-github-lambda-deploy-${var.environment}"
  iam_github_lambda_deploy_policy = "${var.project_name}-github-lambda-deploy-policy-${var.environment}"

  security_group_batch_name  = "${var.project_name}-batch-${var.environment}"
  iam_batch_execution_name   = "${var.project_name}-batch-execution-${var.environment}"
  iam_batch_execution_policy = "${var.project_name}-batch-execution-policy-${var.environment}"
  batch_dbt_name             = "${var.project_name}-dbt-${var.environment}"
  ecr_dbt_name               = "${var.project_name}-dbt-${var.environment}"

  iam_start_dbt_name                 = "${var.project_name}-start-dbt-${var.environment}"
  iam_start_dbt_policy               = "${var.project_name}-start-dbt-policy-${var.environment}"
  scheduler_dbt_name                 = "${var.project_name}-dbt-${var.environment}"
  eventbridge_statement_results_name = "${var.project_name}-statement-results-${var.environment}"
  eventbridge_statement_loaded_name  = "${var.project_name}-statement-loaded-${var.environment}"

  eventbridge_dbt_failed_name    = "${var.project_name}-dbt-failed-${var.environment}"
  eventbridge_dbt_succeeded_name = "${var.project_name}-dbt-succeeded-${var.environment}"
  eventbridge_alarms_name        = "${var.project_name}-alarms-${var.environment}"
  metric_dbt_finished_name       = "${var.project_name}-dbt-finished-${var.environment}"
  alarm_dbt_missing_name         = "${var.project_name}-dbt-missing-${var.environment}"

  # In a result Lambda names the function with its version, $LATEST here. The plain ARN is for safety.
  anonymize_statements_result_arns = [
    aws_lambda_function.anonymize_statements.arn,
    "${aws_lambda_function.anonymize_statements.arn}:$LATEST"
  ]
  load_statements_result_arns = [
    aws_lambda_function.load_statements.arn,
    "${aws_lambda_function.load_statements.arn}:$LATEST"
  ]

  # dbt takes the parts of the connection string one by one. The query string is left out:
  # dbt/profiles.yml sets sslmode itself. Terraform cannot decode %XX, see aws_ssm_parameter.neon_password.
  neon = regex(
    "^postgres(?:ql)?://(?P<user>[^:@/]+):(?P<password>[^@]+)@(?P<host>[^:/?]+)(?::(?P<port>[0-9]+))?/(?P<database>[^?]+)",
    var.neon_database_url
  )
  ssm_neon_password_name = "/${var.project_name}/${var.environment}/neon/password"
  ssm_neon_url_name      = "/${var.project_name}/${var.environment}/neon/url"

  common_tags = {
    Project     = var.project_name
    Environment = var.environment
    ManagedBy   = "Terraform"
  }
}
