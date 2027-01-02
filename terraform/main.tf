terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }

  backend "s3" {
    bucket       = "shared-tfstate-my-de-bootcamp"
    key          = "family-budget/terraform.tfstate"
    region       = "eu-central-1"
    use_lockfile = true
    encrypt      = true
  }
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = local.common_tags
  }
}

resource "aws_s3_bucket" "data_landing_zone" {
  bucket = local.s3_landing_bucket_name
  # A bucket that still holds objects cannot be destroyed.
  force_destroy = false
}

# Keeps the previous version of an overwritten or deleted object, so it can be restored.
resource "aws_s3_bucket_versioning" "data_landing_zone_versioning" {
  bucket = aws_s3_bucket.data_landing_zone.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "data_landing_zone_lifecycle" {
  bucket = aws_s3_bucket.data_landing_zone.id

  # Old versions of the statements (source=*) have no rule that deletes them: they are small, and an
  # overwritten or deleted statement must stay restorable.
  rule {
    id     = "clean-up-leftovers"
    status = "Enabled"

    filter {}

    expiration {
      expired_object_delete_marker = true
    }

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }

  # The backups overwrite the same objects: the current version and the older ones named here are kept.
  rule {
    id     = "keep-2-daily-backups"
    status = "Enabled"

    filter {
      prefix = local.s3_backup_daily_prefix
    }

    noncurrent_version_expiration {
      newer_noncurrent_versions = 1
      noncurrent_days           = 1
    }
  }

  rule {
    id     = "keep-2-weekly-backups"
    status = "Enabled"

    filter {
      prefix = local.s3_backup_weekly_prefix
    }

    noncurrent_version_expiration {
      newer_noncurrent_versions = 1
      noncurrent_days           = 1
    }
  }

  rule {
    id     = "keep-1-manual-backup"
    status = "Enabled"

    filter {
      prefix = local.s3_backup_manual_prefix
    }

    noncurrent_version_expiration {
      noncurrent_days = 1
    }
  }

  # These rules apply only to replaced or deleted versions; current objects never expire.
  rule {
    id     = "expire-old-lambda-packages"
    status = "Enabled"

    filter {
      prefix = "lambda/"
    }

    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_retention_days
    }
  }

  rule {
    id     = "expire-old-anonymized-copies"
    status = "Enabled"

    filter {
      prefix = "anonymized/"
    }

    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_retention_days
    }
  }

  rule {
    id     = "expire-old-backups"
    status = "Enabled"

    filter {
      prefix = "backups/"
    }

    noncurrent_version_expiration {
      noncurrent_days = var.noncurrent_version_retention_days
    }
  }

  depends_on = [aws_s3_bucket_versioning.data_landing_zone_versioning]
}

resource "aws_s3_bucket_public_access_block" "data_landing_zone_access_block" {
  bucket = aws_s3_bucket.data_landing_zone.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

data "aws_iam_policy_document" "data_landing_zone_tls_only" {
  statement {
    principals {
      type        = "*"
      identifiers = ["*"]
    }

    effect = "Deny"
    actions = [
      "s3:*"
    ]

    resources = [
      aws_s3_bucket.data_landing_zone.arn,
      "${aws_s3_bucket.data_landing_zone.arn}/*"
    ]

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }
}

resource "aws_s3_bucket_policy" "data_landing_zone_tls_only" {
  bucket = aws_s3_bucket.data_landing_zone.id
  policy = data.aws_iam_policy_document.data_landing_zone_tls_only.json
}

resource "aws_iam_user" "data_loader" {
  name          = local.iam_data_loader_name
  force_destroy = true
}

resource "aws_iam_access_key" "data_loader_keys" {
  user = aws_iam_user.data_loader.name
}

data "aws_iam_policy_document" "data_loader_policy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject"
    ]
    resources = ["${aws_s3_bucket.data_landing_zone.arn}/source=*"]
  }
}

resource "aws_iam_user_policy" "data_loader_policy" {
  name   = local.iam_data_loader_policy
  user   = aws_iam_user.data_loader.name
  policy = data.aws_iam_policy_document.data_loader_policy.json
}

resource "aws_s3_object" "anonymize_statements_zip" {
  bucket      = aws_s3_bucket.data_landing_zone.id
  key         = "lambda/anonymize_statements.zip"
  source      = "${path.module}/../dist/anonymize_statements.zip"
  source_hash = filemd5("${path.module}/../dist/anonymize_statements.zip")

  # GitHub Actions replaces the package after the first upload.
  lifecycle {
    ignore_changes = [source_hash, tags_all]
  }
}

data "aws_iam_policy_document" "anonymize_statements_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "anonymize_statements" {
  name               = local.iam_anonymize_statements_name
  assume_role_policy = data.aws_iam_policy_document.anonymize_statements_assume_role.json
}

resource "aws_cloudwatch_log_group" "anonymize_statements" {
  name              = "/aws/lambda/${local.lambda_anonymize_statements_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "anonymize_statements_policy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:GetObject"
    ]
    resources = ["${aws_s3_bucket.data_landing_zone.arn}/source=*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject"
    ]
    resources = ["${aws_s3_bucket.data_landing_zone.arn}/anonymized/*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "events:PutEvents"
    ]
    resources = [data.aws_cloudwatch_event_bus.default.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.anonymize_statements.arn}:*"]
  }
}

resource "aws_iam_role_policy" "anonymize_statements_policy" {
  name   = local.iam_anonymize_statements_policy
  role   = aws_iam_role.anonymize_statements.name
  policy = data.aws_iam_policy_document.anonymize_statements_policy.json
}

resource "aws_lambda_function" "anonymize_statements" {
  function_name     = local.lambda_anonymize_statements_name
  role              = aws_iam_role.anonymize_statements.arn
  s3_bucket         = aws_s3_object.anonymize_statements_zip.bucket
  s3_key            = aws_s3_object.anonymize_statements_zip.key
  s3_object_version = aws_s3_object.anonymize_statements_zip.version_id
  runtime           = "python3.12"
  architectures     = ["x86_64"]
  handler           = "ingestion.handler.handler"
  memory_size       = 512
  timeout           = 60

  environment {
    variables = {
      CARD_OWNERS = jsonencode(var.card_owners)
    }
  }

  # The code is updated by GitHub Actions.
  lifecycle {
    ignore_changes = [s3_object_version]
  }
}

resource "aws_lambda_permission" "anonymize_statements" {
  statement_id  = "AllowExecutionFromS3Bucket"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.anonymize_statements.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.data_landing_zone.arn
}

# Only failures: after a success the loader starts, and it reports the result.
resource "aws_lambda_function_event_invoke_config" "anonymize_statements" {
  function_name = aws_lambda_function.anonymize_statements.function_name

  destination_config {
    on_failure {
      destination = data.aws_cloudwatch_event_bus.default.arn
    }
  }

  # AWS checks the role's right to call the destination.
  depends_on = [aws_iam_role_policy.anonymize_statements_policy]
}

data "aws_iam_policy_document" "load_statements_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "load_statements" {
  name               = local.iam_load_statements_name
  assume_role_policy = data.aws_iam_policy_document.load_statements_assume_role.json
}

resource "aws_cloudwatch_log_group" "load_statements" {
  name              = "/aws/lambda/${local.lambda_load_statements_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "load_statements_policy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:GetObject"
    ]
    resources = ["${aws_s3_bucket.data_landing_zone.arn}/anonymized/*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "events:PutEvents"
    ]
    resources = [data.aws_cloudwatch_event_bus.default.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameter"
    ]
    resources = [aws_ssm_parameter.neon_url.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.load_statements.arn}:*"]
  }
}

resource "aws_iam_role_policy" "load_statements_policy" {
  name   = local.iam_load_statements_policy
  role   = aws_iam_role.load_statements.name
  policy = data.aws_iam_policy_document.load_statements_policy.json
}

resource "aws_lambda_function" "load_statements" {
  function_name     = local.lambda_load_statements_name
  role              = aws_iam_role.load_statements.arn
  s3_bucket         = aws_s3_object.anonymize_statements_zip.bucket
  s3_key            = aws_s3_object.anonymize_statements_zip.key
  s3_object_version = aws_s3_object.anonymize_statements_zip.version_id
  runtime           = "python3.12"
  architectures     = ["x86_64"]
  handler           = "ingestion.load.handler"
  memory_size       = 512
  timeout           = 60

  environment {
    variables = {
      NEON_URL_PARAMETER = aws_ssm_parameter.neon_url.name
    }
  }

  # The code is updated by GitHub Actions.
  lifecycle {
    ignore_changes = [s3_object_version]
  }

  # The function reads the connection string with this right.
  depends_on = [aws_iam_role_policy.load_statements_policy]
}

resource "aws_lambda_permission" "load_statements" {
  statement_id  = "AllowExecutionFromS3Bucket"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.load_statements.function_name
  principal     = "s3.amazonaws.com"
  source_arn    = aws_s3_bucket.data_landing_zone.arn
}

resource "aws_lambda_function_event_invoke_config" "load_statements" {
  function_name = aws_lambda_function.load_statements.function_name

  destination_config {
    on_failure {
      destination = data.aws_cloudwatch_event_bus.default.arn
    }

    on_success {
      destination = data.aws_cloudwatch_event_bus.default.arn
    }
  }

  # AWS checks the role's right to call the destination.
  depends_on = [aws_iam_role_policy.load_statements_policy]
}

resource "aws_s3_bucket_notification" "data_landing_zone_notification" {
  bucket = aws_s3_bucket.data_landing_zone.id

  lambda_function {
    lambda_function_arn = aws_lambda_function.anonymize_statements.arn
    events              = ["s3:ObjectCreated:*"]
    # "source=": S3 expects special characters in a filter URL-encoded.
    filter_prefix = "source%3D"
  }

  lambda_function {
    lambda_function_arn = aws_lambda_function.load_statements.arn
    events              = ["s3:ObjectCreated:*"]
    filter_prefix       = "anonymized/"
  }

  depends_on = [
    aws_lambda_permission.anonymize_statements,
    aws_lambda_permission.load_statements
  ]
}

data "aws_caller_identity" "current" {}

# The results of the statement functions go here, and AWS sends its own events about alarms and Batch jobs.
# Who gets them is set by the rules at the end of this file.
data "aws_cloudwatch_event_bus" "default" {
  name = "default"
}

resource "aws_s3_object" "bot_zip" {
  bucket      = aws_s3_bucket.data_landing_zone.id
  key         = "lambda/bot.zip"
  source      = "${path.module}/../dist/bot.zip"
  source_hash = filemd5("${path.module}/../dist/bot.zip")

  # GitHub Actions replaces the package after the first upload.
  lifecycle {
    ignore_changes = [source_hash, tags_all]
  }
}

data "aws_iam_policy_document" "bot_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "bot" {
  name               = local.iam_bot_name
  assume_role_policy = data.aws_iam_policy_document.bot_assume_role.json
}

resource "aws_cloudwatch_log_group" "bot" {
  name              = "/aws/lambda/${local.lambda_bot_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "bot_policy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject"
    ]
    resources = ["${aws_s3_bucket.data_landing_zone.arn}/source=*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameters"
    ]
    resources = local.ssm_bot_parameter_arns
  }
  statement {
    effect = "Allow"
    actions = [
      "lambda:InvokeFunction"
    ]
    resources = [aws_lambda_function.backup_bot.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameter"
    ]
    resources = [aws_ssm_parameter.neon_url.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.bot.arn}:*"]
  }
}

resource "aws_iam_role_policy" "bot_policy" {
  name   = local.iam_bot_policy
  role   = aws_iam_role.bot.name
  policy = data.aws_iam_policy_document.bot_policy.json
}

resource "aws_lambda_function" "bot" {
  function_name     = local.lambda_bot_name
  role              = aws_iam_role.bot.arn
  s3_bucket         = aws_s3_object.bot_zip.bucket
  s3_key            = aws_s3_object.bot_zip.key
  s3_object_version = aws_s3_object.bot_zip.version_id
  runtime           = "python3.12"
  architectures     = ["x86_64"]
  handler           = "bot.webhook.handler"
  memory_size       = 1024
  timeout           = 60

  environment {
    variables = {
      NEON_URL_PARAMETER         = aws_ssm_parameter.neon_url.name
      AWS_S3_LANDING_BUCKET_NAME = aws_s3_bucket.data_landing_zone.bucket
      BOT_TIMEZONE               = var.bot_timezone
      # For /backup.
      BACKUP_FUNCTION_NAME = aws_lambda_function.backup_bot.function_name
      # The Telegram token and the user IDs are there; GitHub Actions writes them.
      BOT_PARAMETERS_PREFIX = local.ssm_bot_prefix
    }
  }

  # The code is updated by GitHub Actions.
  lifecycle {
    ignore_changes = [s3_object_version]
  }

  # The function reads the connection string with this right.
  depends_on = [aws_iam_role_policy.bot_policy]
}

# The webhook address. It is public, the bot itself rejects everyone without Telegram's secret token.
resource "aws_lambda_function_url" "bot" {
  function_name      = aws_lambda_function.bot.function_name
  authorization_type = "NONE"
}

# A public address needs both permissions.
resource "aws_lambda_permission" "bot_url" {
  statement_id           = "AllowPublicFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.bot.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "bot_url_invoke" {
  statement_id             = "AllowPublicInvokeViaFunctionUrl"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.bot.function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_s3_object" "maintenance_zip" {
  bucket      = aws_s3_bucket.data_landing_zone.id
  key         = "lambda/maintenance.zip"
  source      = "${path.module}/../dist/maintenance.zip"
  source_hash = filemd5("${path.module}/../dist/maintenance.zip")

  # GitHub Actions replaces the package after the first upload.
  lifecycle {
    ignore_changes = [source_hash, tags_all]
  }
}

data "aws_iam_policy_document" "migrate_bot_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "migrate_bot" {
  name               = local.iam_migrate_bot_name
  assume_role_policy = data.aws_iam_policy_document.migrate_bot_assume_role.json
}

resource "aws_cloudwatch_log_group" "migrate_bot" {
  name              = "/aws/lambda/${local.lambda_migrate_bot_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "migrate_bot_policy" {
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameter"
    ]
    resources = [aws_ssm_parameter.neon_url.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.migrate_bot.arn}:*"]
  }
}

resource "aws_iam_role_policy" "migrate_bot_policy" {
  name   = local.iam_migrate_bot_policy
  role   = aws_iam_role.migrate_bot.name
  policy = data.aws_iam_policy_document.migrate_bot_policy.json
}

resource "aws_lambda_function" "migrate_bot" {
  function_name     = local.lambda_migrate_bot_name
  role              = aws_iam_role.migrate_bot.arn
  s3_bucket         = aws_s3_object.maintenance_zip.bucket
  s3_key            = aws_s3_object.maintenance_zip.key
  s3_object_version = aws_s3_object.maintenance_zip.version_id
  runtime           = "python3.12"
  architectures     = ["x86_64"]
  handler           = "maintenance.migrate.handler"
  memory_size       = 512
  timeout           = 120

  environment {
    variables = {
      NEON_URL_PARAMETER = aws_ssm_parameter.neon_url.name
    }
  }

  # The code is updated by GitHub Actions.
  lifecycle {
    ignore_changes = [s3_object_version]
  }

  # The function reads the connection string with this right.
  depends_on = [aws_iam_role_policy.migrate_bot_policy]
}

data "aws_iam_policy_document" "backup_bot_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "backup_bot" {
  name               = local.iam_backup_bot_name
  assume_role_policy = data.aws_iam_policy_document.backup_bot_assume_role.json
}

resource "aws_cloudwatch_log_group" "backup_bot" {
  name              = "/aws/lambda/${local.lambda_backup_bot_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "backup_bot_policy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject"
    ]
    resources = [
      "${aws_s3_bucket.data_landing_zone.arn}/${local.s3_backup_daily_prefix}*",
      "${aws_s3_bucket.data_landing_zone.arn}/${local.s3_backup_weekly_prefix}*",
      "${aws_s3_bucket.data_landing_zone.arn}/${local.s3_backup_manual_prefix}*"
    ]
  }
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameter"
    ]
    resources = [aws_ssm_parameter.neon_url.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.backup_bot.arn}:*"]
  }
}

resource "aws_iam_role_policy" "backup_bot_policy" {
  name   = local.iam_backup_bot_policy
  role   = aws_iam_role.backup_bot.name
  policy = data.aws_iam_policy_document.backup_bot_policy.json
}

resource "aws_lambda_function" "backup_bot" {
  function_name     = local.lambda_backup_bot_name
  role              = aws_iam_role.backup_bot.arn
  s3_bucket         = aws_s3_object.maintenance_zip.bucket
  s3_key            = aws_s3_object.maintenance_zip.key
  s3_object_version = aws_s3_object.maintenance_zip.version_id
  runtime           = "python3.12"
  architectures     = ["x86_64"]
  handler           = "maintenance.backup.handler"
  memory_size       = 512
  timeout           = 120

  environment {
    variables = {
      NEON_URL_PARAMETER         = aws_ssm_parameter.neon_url.name
      AWS_S3_LANDING_BUCKET_NAME = aws_s3_bucket.data_landing_zone.bucket
    }
  }

  # The code is updated by GitHub Actions.
  lifecycle {
    ignore_changes = [s3_object_version]
  }

  # The function reads the connection string with this right.
  depends_on = [aws_iam_role_policy.backup_bot_policy]
}

resource "aws_cloudwatch_event_rule" "backup_bot" {
  name                = local.eventbridge_backup_bot_name
  description         = "Nightly copy of the bot's data"
  schedule_expression = var.backup_schedule
}

resource "aws_cloudwatch_event_target" "backup_bot" {
  rule = aws_cloudwatch_event_rule.backup_bot.name
  arn  = aws_lambda_function.backup_bot.arn
}

resource "aws_lambda_permission" "backup_bot" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.backup_bot.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.backup_bot.arn
}

# Writes in Telegram. The rules at the end of this file pass it the alarms, the failed dbt jobs
# and the results of the statement functions.
data "aws_iam_policy_document" "alert_bot_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]
  }
}

resource "aws_iam_role" "alert_bot" {
  name               = local.iam_alert_bot_name
  assume_role_policy = data.aws_iam_policy_document.alert_bot_assume_role.json
}

resource "aws_cloudwatch_log_group" "alert_bot" {
  name              = "/aws/lambda/${local.lambda_alert_bot_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "alert_bot_policy" {
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameters"
    ]
    resources = local.ssm_bot_parameter_arns
  }
  # To read who sent a statement: the metadata of an object needs the same right as the object.
  statement {
    effect = "Allow"
    actions = [
      "s3:GetObject"
    ]
    resources = [
      "${aws_s3_bucket.data_landing_zone.arn}/source=*",
      "${aws_s3_bucket.data_landing_zone.arn}/anonymized/*"
    ]
  }
  # To read which dbt checks failed.
  statement {
    effect = "Allow"
    actions = [
      "logs:GetLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.batch.arn}:log-stream:*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.alert_bot.arn}:*"]
  }
}

resource "aws_iam_role_policy" "alert_bot_policy" {
  name   = local.iam_alert_bot_policy
  role   = aws_iam_role.alert_bot.name
  policy = data.aws_iam_policy_document.alert_bot_policy.json
}

resource "aws_lambda_function" "alert_bot" {
  function_name     = local.lambda_alert_bot_name
  role              = aws_iam_role.alert_bot.arn
  s3_bucket         = aws_s3_object.maintenance_zip.bucket
  s3_key            = aws_s3_object.maintenance_zip.key
  s3_object_version = aws_s3_object.maintenance_zip.version_id
  runtime           = "python3.12"
  architectures     = ["x86_64"]
  handler           = "maintenance.alert.handler"
  memory_size       = 256
  timeout           = 30

  environment {
    variables = {
      BOT_PARAMETERS_PREFIX = local.ssm_bot_prefix
    }
  }

  # The code is updated by GitHub Actions.
  lifecycle {
    ignore_changes = [s3_object_version]
  }
}

resource "aws_cloudwatch_metric_alarm" "backup_bot_failed" {
  alarm_name          = local.alarm_backup_bot_failed_name
  alarm_description   = "The nightly copy of the bot's data failed. Lambda tries twice more; the reason is in the function's log."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.backup_bot.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}

# Counts the nightly copies that are in S3. A copy made by /backup has another key and does not count.
resource "aws_cloudwatch_log_metric_filter" "backup_bot_written" {
  name           = local.metric_backup_bot_written_name
  log_group_name = aws_cloudwatch_log_group.backup_bot.name
  pattern        = "\"Wrote ${local.s3_backup_daily_prefix}\""

  metric_transformation {
    name      = local.metric_backup_bot_written_name
    namespace = var.project_name
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "backup_bot_missing" {
  alarm_name          = local.alarm_backup_bot_missing_name
  alarm_description   = "There has been no nightly copy of the bot's data for 26 hours."
  namespace           = aws_cloudwatch_log_metric_filter.backup_bot_written.metric_transformation[0].namespace
  metric_name         = aws_cloudwatch_log_metric_filter.backup_bot_written.metric_transformation[0].name
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 26
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
}

# Lets GitHub Actions sign in to AWS with short-lived tokens instead of keys.
resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

data "aws_iam_policy_document" "github_lambda_deploy_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Federated"
      identifiers = [aws_iam_openid_connect_provider.github.arn]
    }
    actions = ["sts:AssumeRoleWithWebIdentity"]

    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:aud"
      values   = ["sts.amazonaws.com"]
    }

    # Only the main branch of this repository, the same one as in deploy_lambda.yaml.
    # The numbers are GitHub's permanent ids of the owner and the repository.
    condition {
      test     = "StringEquals"
      variable = "token.actions.githubusercontent.com:sub"
      values   = ["repo:shdrn2402@48353042/family-budget-bot@698203800:ref:refs/heads/main"]
    }
  }
}

resource "aws_iam_role" "github_lambda_deploy" {
  name               = local.iam_github_lambda_deploy_name
  assume_role_policy = data.aws_iam_policy_document.github_lambda_deploy_assume_role.json
}

data "aws_iam_policy_document" "github_lambda_deploy_policy" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject",
      # Lambda reads the package with the rights of the caller.
      "s3:GetObject",
      "s3:GetObjectVersion"
    ]
    resources = [
      "${aws_s3_bucket.data_landing_zone.arn}/${aws_s3_object.anonymize_statements_zip.key}",
      "${aws_s3_bucket.data_landing_zone.arn}/${aws_s3_object.bot_zip.key}",
      "${aws_s3_bucket.data_landing_zone.arn}/${aws_s3_object.maintenance_zip.key}"
    ]
  }
  statement {
    effect = "Allow"
    actions = [
      "lambda:UpdateFunctionCode"
    ]
    resources = [
      aws_lambda_function.anonymize_statements.arn,
      aws_lambda_function.load_statements.arn,
      aws_lambda_function.bot.arn,
      aws_lambda_function.migrate_bot.arn,
      aws_lambda_function.backup_bot.arn,
      aws_lambda_function.alert_bot.arn
    ]
  }
  # To see whether the functions exist and whether an update is finished.
  statement {
    effect = "Allow"
    actions = [
      "lambda:GetFunctionConfiguration"
    ]
    resources = [
      aws_lambda_function.bot.arn,
      aws_lambda_function.migrate_bot.arn,
      aws_lambda_function.backup_bot.arn,
      aws_lambda_function.alert_bot.arn
    ]
  }
  statement {
    effect = "Allow"
    actions = [
      "lambda:InvokeFunction"
    ]
    resources = [aws_lambda_function.migrate_bot.arn]
  }
  statement {
    effect = "Allow"
    actions = [
      "ssm:PutParameter"
    ]
    resources = local.ssm_bot_parameter_arns
  }
  # To push the dbt image. Signing in to ECR cannot be limited to one repository.
  statement {
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:InitiateLayerUpload",
      "ecr:UploadLayerPart",
      "ecr:CompleteLayerUpload",
      "ecr:PutImage",
      "ecr:BatchGetImage"
    ]
    resources = [aws_ecr_repository.dbt.arn]
  }
}

resource "aws_iam_role_policy" "github_lambda_deploy_policy" {
  name   = local.iam_github_lambda_deploy_policy
  role   = aws_iam_role.github_lambda_deploy.name
  policy = data.aws_iam_policy_document.github_lambda_deploy_policy.json
}

resource "aws_ecr_repository" "dbt" {
  name = local.ecr_dbt_name

  # Basic scanning, free of charge.
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "dbt" {
  repository = aws_ecr_repository.dbt.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Keep the last 3 images"
        selection = {
          tagStatus   = "any"
          countType   = "imageCountMoreThan"
          countNumber = 3
        }
        action = { type = "expire" }
      }
    ]
  })
}

# The whole connection string, for the functions that use the database. They get only its name.
resource "aws_ssm_parameter" "neon_url" {
  name  = local.ssm_neon_url_name
  type  = "SecureString"
  tier  = "Standard"
  value = var.neon_database_url
}

# The password from neon_database_url, for the dbt job only.
resource "aws_ssm_parameter" "neon_password" {
  name  = local.ssm_neon_password_name
  type  = "SecureString"
  tier  = "Standard"
  value = local.neon.password

  lifecycle {
    precondition {
      condition     = !strcontains("${local.neon.user}${local.neon.password}", "%")
      error_message = "The user or the password in neon_database_url is percent-encoded: dbt would get it undecoded."
    }
  }
}

data "aws_vpc" "default" {
  default = true
}

data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }
  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

# The jobs only call out: HTTPS for the image, the password and the logs, 5432 for Neon.
# The description below is out of date: changing it would replace the group, which is in use.
resource "aws_security_group" "batch" {
  name        = local.security_group_batch_name
  description = "AWS Batch jobs: outgoing HTTPS only"
  vpc_id      = data.aws_vpc.default.id

  egress {
    description = "HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
  # Neon has no fixed addresses.
  egress {
    description = "PostgreSQL"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_cloudwatch_log_group" "batch" {
  name              = "/aws/batch/${local.batch_dbt_name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "batch_execution_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

# Used by AWS to start a job, not by the code inside it.
resource "aws_iam_role" "batch_execution" {
  name               = local.iam_batch_execution_name
  assume_role_policy = data.aws_iam_policy_document.batch_execution_assume_role.json
}

data "aws_iam_policy_document" "batch_execution_policy" {
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]
    resources = ["${aws_cloudwatch_log_group.batch.arn}:*"]
  }
  statement {
    effect    = "Allow"
    actions   = ["ssm:GetParameters"]
    resources = [aws_ssm_parameter.neon_password.arn]
  }
  # Signing in to ECR cannot be limited to one repository.
  statement {
    effect    = "Allow"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }
  statement {
    effect = "Allow"
    actions = [
      "ecr:BatchCheckLayerAvailability",
      "ecr:GetDownloadUrlForLayer",
      "ecr:BatchGetImage"
    ]
    resources = [aws_ecr_repository.dbt.arn]
  }
}

resource "aws_iam_role_policy" "batch_execution_policy" {
  name   = local.iam_batch_execution_policy
  role   = aws_iam_role.batch_execution.name
  policy = data.aws_iam_policy_document.batch_execution_policy.json
}

# One vCPU in total and one per job, so only one job runs at a time.
resource "aws_batch_compute_environment" "dbt" {
  name = local.batch_dbt_name
  type = "MANAGED"

  compute_resources {
    type               = "FARGATE"
    max_vcpus          = 1
    subnets            = data.aws_subnets.default.ids
    security_group_ids = [aws_security_group.batch.id]
  }
}

resource "aws_batch_job_queue" "dbt" {
  name     = local.batch_dbt_name
  state    = "ENABLED"
  priority = 1

  compute_environment_order {
    order               = 1
    compute_environment = aws_batch_compute_environment.dbt.arn
  }
}

resource "aws_batch_job_definition" "dbt" {
  name                  = local.batch_dbt_name
  type                  = "container"
  platform_capabilities = ["FARGATE"]

  container_properties = jsonencode({
    image = "${aws_ecr_repository.dbt.repository_url}:latest"
    # The image starts dbt. Without a target dbt would build into dbt_dev.
    command          = ["build", "--target", "prod"]
    executionRoleArn = aws_iam_role.batch_execution.arn
    resourceRequirements = [
      { type = "VCPU", value = "1" },
      { type = "MEMORY", value = "2048" }
    ]
    environment = [
      { name = "DB_HOST", value = local.neon.host },
      { name = "DB_PORT", value = coalesce(local.neon.port, "5432") },
      { name = "DB_NAME", value = local.neon.database },
      { name = "DB_USER", value = local.neon.user }
    ]
    secrets = [
      { name = "DB_PASSWORD", valueFrom = aws_ssm_parameter.neon_password.arn }
    ]
    # There is no NAT gateway: without a public IP the image cannot be pulled.
    networkConfiguration = {
      assignPublicIp = "ENABLED"
    }
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = aws_cloudwatch_log_group.batch.name
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "dbt"
      }
    }
  })

  retry_strategy {
    attempts = 1
  }

  timeout {
    attempt_duration_seconds = 900
  }
}

# Starts the dbt job: the nightly schedule and the rule for a loaded statement.
data "aws_iam_policy_document" "start_dbt_assume_role" {
  statement {
    effect = "Allow"
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com", "events.amazonaws.com"]
    }
    actions = ["sts:AssumeRole"]

    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "start_dbt" {
  name               = local.iam_start_dbt_name
  assume_role_policy = data.aws_iam_policy_document.start_dbt_assume_role.json
}

data "aws_iam_policy_document" "start_dbt_policy" {
  statement {
    effect = "Allow"
    actions = [
      "batch:SubmitJob"
    ]
    resources = [
      aws_batch_job_queue.dbt.arn,
      # Without a revision and with any: the job is submitted by name, and AWS takes the latest one.
      aws_batch_job_definition.dbt.arn_prefix,
      "${aws_batch_job_definition.dbt.arn_prefix}:*"
    ]
  }
}

resource "aws_iam_role_policy" "start_dbt_policy" {
  name   = local.iam_start_dbt_policy
  role   = aws_iam_role.start_dbt.name
  policy = data.aws_iam_policy_document.start_dbt_policy.json
}

# Right after the nightly copy (backup_schedule): Neon sleeps about 5 minutes after it,
# so both fit in one wake-up. Change the two schedules together.
resource "aws_scheduler_schedule" "dbt" {
  name                         = local.scheduler_dbt_name
  description                  = "Nightly dbt build"
  schedule_expression          = var.dbt_schedule
  schedule_expression_timezone = "UTC"

  flexible_time_window {
    mode = "OFF"
  }

  target {
    arn      = "arn:aws:scheduler:::aws-sdk:batch:submitJob"
    role_arn = aws_iam_role.start_dbt.arn
    input = jsonencode({
      JobName       = "${local.batch_dbt_name}-nightly"
      JobQueue      = aws_batch_job_queue.dbt.arn
      JobDefinition = aws_batch_job_definition.dbt.name
    })
  }
}

resource "aws_cloudwatch_event_rule" "statement_results" {
  name        = local.eventbridge_statement_results_name
  description = "Results of the statement functions, for the message in Telegram"

  event_pattern = jsonencode({
    source = ["lambda"]
    detail-type = [
      "Lambda Function Invocation Result - Success",
      "Lambda Function Invocation Result - Failure"
    ]
    detail = {
      requestContext = {
        functionArn = concat(local.anonymize_statements_result_arns, local.load_statements_result_arns)
      }
    }
  })
}

resource "aws_cloudwatch_event_target" "statement_results" {
  rule = aws_cloudwatch_event_rule.statement_results.name
  arn  = aws_lambda_function.alert_bot.arn
  # Only the function's result, without the event around it: maintenance/alert.py expects it so.
  input_path = "$.detail"
}

resource "aws_lambda_permission" "alert_bot_statement_results" {
  statement_id  = "AllowExecutionFromEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.alert_bot.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.statement_results.arn
}

resource "aws_cloudwatch_event_rule" "statement_loaded" {
  name        = local.eventbridge_statement_loaded_name
  description = "A statement is in the database, dbt can run"

  event_pattern = jsonencode({
    source      = ["lambda"]
    detail-type = ["Lambda Function Invocation Result - Success"]
    detail = {
      requestContext = {
        functionArn = local.load_statements_result_arns
      }
    }
  })
}

resource "aws_cloudwatch_event_target" "statement_loaded" {
  rule     = aws_cloudwatch_event_rule.statement_loaded.name
  arn      = aws_batch_job_queue.dbt.arn
  role_arn = aws_iam_role.start_dbt.arn

  batch_target {
    job_definition = aws_batch_job_definition.dbt.name
    job_name       = "${local.batch_dbt_name}-statement"
  }
}

resource "aws_cloudwatch_event_rule" "dbt_failed" {
  name        = local.eventbridge_dbt_failed_name
  description = "A dbt job failed, for the message in Telegram"

  event_pattern = jsonencode({
    source      = ["aws.batch"]
    detail-type = ["Batch Job State Change"]
    detail = {
      status   = ["FAILED"]
      jobQueue = [aws_batch_job_queue.dbt.arn]
    }
  })
}

resource "aws_cloudwatch_event_target" "dbt_failed" {
  rule = aws_cloudwatch_event_rule.dbt_failed.name
  arn  = aws_lambda_function.alert_bot.arn
}

resource "aws_lambda_permission" "alert_bot_dbt_failed" {
  statement_id  = "AllowExecutionFromDbtFailedRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.alert_bot.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.dbt_failed.arn
}

resource "aws_cloudwatch_event_rule" "dbt_succeeded" {
  name        = local.eventbridge_dbt_succeeded_name
  description = "A dbt job succeeded, the bot can tell about new purchases without a category"

  event_pattern = jsonencode({
    source      = ["aws.batch"]
    detail-type = ["Batch Job State Change"]
    detail = {
      status   = ["SUCCEEDED"]
      jobQueue = [aws_batch_job_queue.dbt.arn]
    }
  })
}

resource "aws_cloudwatch_event_target" "dbt_succeeded" {
  rule = aws_cloudwatch_event_rule.dbt_succeeded.name
  arn  = aws_lambda_function.bot.arn
  # The task is in bot/webhook.py.
  input = jsonencode({ task = "report_uncategorized" })
}

resource "aws_lambda_permission" "bot_dbt_succeeded" {
  statement_id  = "AllowExecutionFromDbtSucceededRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.bot.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.dbt_succeeded.arn
}

# Counts the dbt runs that came to the end, with errors or without: dbt_failed tells about the errors.
resource "aws_cloudwatch_log_metric_filter" "dbt_finished" {
  name           = local.metric_dbt_finished_name
  log_group_name = aws_cloudwatch_log_group.batch.name
  pattern        = "\"Done. PASS=\""

  metric_transformation {
    name      = local.metric_dbt_finished_name
    namespace = var.project_name
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "dbt_missing" {
  alarm_name          = local.alarm_dbt_missing_name
  alarm_description   = "dbt has not finished for 26 hours."
  namespace           = aws_cloudwatch_log_metric_filter.dbt_finished.metric_transformation[0].namespace
  metric_name         = aws_cloudwatch_log_metric_filter.dbt_finished.metric_transformation[0].name
  statistic           = "Sum"
  period              = 3600
  evaluation_periods  = 26
  threshold           = 1
  comparison_operator = "LessThanThreshold"
  treat_missing_data  = "breaching"
}

# The alarms have no actions of their own: this rule passes them on.
resource "aws_cloudwatch_event_rule" "alarms" {
  name        = local.eventbridge_alarms_name
  description = "Alarms about the nightly copy and dbt, for the message in Telegram"

  event_pattern = jsonencode({
    source      = ["aws.cloudwatch"]
    detail-type = ["CloudWatch Alarm State Change"]
    resources = [
      aws_cloudwatch_metric_alarm.backup_bot_failed.arn,
      aws_cloudwatch_metric_alarm.backup_bot_missing.arn,
      aws_cloudwatch_metric_alarm.dbt_missing.arn
    ]
    detail = {
      state = {
        value = ["ALARM"]
      }
    }
  })
}

resource "aws_cloudwatch_event_target" "alarms" {
  rule = aws_cloudwatch_event_rule.alarms.name
  arn  = aws_lambda_function.alert_bot.arn
}

resource "aws_lambda_permission" "alert_bot_alarms" {
  statement_id  = "AllowExecutionFromAlarmsRule"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.alert_bot.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.alarms.arn
}
