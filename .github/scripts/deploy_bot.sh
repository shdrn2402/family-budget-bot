#!/usr/bin/env bash
# Deploys dist/bot.zip and dist/maintenance.zip: stores the bot's secrets in the Parameter Store, applies
# the migrations, then updates the bot. If a step fails, the bot stays on its old code.
# So for a moment the old code works with the new schema: a migration must allow that.
#
# The logs are public. AWS answers with all the settings of a function: --query keeps them out.
set -euo pipefail

: "${BUCKET:?}" "${BOT_FUNCTION:?}" "${MIGRATE_FUNCTION:?}" "${BACKUP_FUNCTION:?}" "${ALERT_FUNCTION:?}" "${PARAMETERS_PREFIX:?}"

# Until `terraform apply` creates the functions there is nothing to deploy to, and the role has no
# rights to them yet. That is not a failure.
for function in "$BOT_FUNCTION" "$MIGRATE_FUNCTION" "$BACKUP_FUNCTION" "$ALERT_FUNCTION"; do
  if ! answer="$(aws lambda get-function-configuration --function-name "$function" \
      --query FunctionName --output text 2>&1)"; then
    if [[ "$answer" == *"(ResourceNotFoundException)"* || "$answer" == *"(AccessDeniedException)"* ]]; then
      echo "::warning::$function is not set up in AWS, the bot was not deployed. Run terraform apply, then this job again."
      exit 0
    fi
    echo "::error::Cannot read $function from AWS"
    exit 1
  fi
done

for name in TELEGRAM_TOKEN ALLOWED_USER_IDS; do
  if [[ -z "${!name:-}" ]]; then
    echo "::error::The GitHub secret $name is empty"
    exit 1
  fi
done

put_parameter() { # name value
  aws ssm put-parameter --name "$PARAMETERS_PREFIX/$1" --value "$2" --type SecureString --overwrite \
    --query Version --output text >/dev/null
}

upload() { # package; prints the version in S3
  aws s3api put-object --bucket "$BUCKET" --key "lambda/$1" --body "dist/$1" --query VersionId --output text
}

update() { # function package version
  aws lambda update-function-code --function-name "$1" \
    --s3-bucket "$BUCKET" --s3-key "lambda/$2" --s3-object-version "$3" --query FunctionName --output text
  aws lambda wait function-updated --function-name "$1"
}

put_parameter telegram-token "$TELEGRAM_TOKEN"
put_parameter allowed-user-ids "$ALLOWED_USER_IDS"

version="$(upload maintenance.zip)"
update "$ALERT_FUNCTION" maintenance.zip "$version"
update "$BACKUP_FUNCTION" maintenance.zip "$version"
update "$MIGRATE_FUNCTION" maintenance.zip "$version"

# The reason of a failure is in the function's log in CloudWatch.
error="$(aws lambda invoke --function-name "$MIGRATE_FUNCTION" --cli-read-timeout 150 \
  --query FunctionError --output text "$(mktemp)")"
if [[ "$error" != "None" ]]; then
  echo "::error::The migrations failed, the bot was not updated"
  exit 1
fi

version="$(upload bot.zip)"
update "$BOT_FUNCTION" bot.zip "$version"
