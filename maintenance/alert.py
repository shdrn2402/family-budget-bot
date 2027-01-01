"""Lambda entry point: tells in Telegram that the nightly copy or dbt failed or stopped coming, and whether
a statement was loaded.

EventBridge calls it with CloudWatch alarms, failed AWS Batch jobs and the results of the statement
functions (terraform/). The message about a statement goes to who sent the file, the others to the admin.
It needs neither the database nor the bot's own function, so it works when they do not.
"""
import json
import logging
import re
import time
import urllib.error
import urllib.request
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote_plus

import boto3
from botocore.config import Config as ClientConfig

from bot.config import SENDER_METADATA
from bot.parameters import read_parameters
from bot.texts import get_text

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Parts of the alarms' names in terraform/locals.tf.
MISSING_ALARM = "backup-bot-missing"
DBT_MISSING_ALARM = "dbt-missing"
LANGUAGE = "ru"  # neither an alarm nor a file says which language the reader has
# The errors of ingestion/handler.py and ingestion/load.py. The error's own text is not shown.
REASONS = {
    "UnknownCardError": "statement_unknown_card",
    "EmptyStatementError": "statement_empty",
    "UnreadableStatementError": "statement_unreadable",
    "LoadError": "statement_not_written",
}
TIMEOUT_SECONDS = 10
# The log group of a Batch job is named after its queue, see terraform/main.tf.
BATCH_LOG_GROUP = "/aws/batch/{queue}"
# In dbt's summary: "15:05:43  [ERROR]: in test some_name (tests/some_name.sql)", with colours.
FAILED_NODE = re.compile(r"^[\d:]+ +\[ERROR\]: in \w+ (\w+) \(")
LOG_END = "Done. PASS="  # dbt's last line, also counted by the metric filter in terraform/main.tf
COLOURS = re.compile(r"\x1b\[[\d;]*m")
# The last lines of a log come a few seconds after the job has ended. With the message it must fit into
# the function's 30 seconds.
LOG_WAIT_SECONDS = 9
LOG_PAUSE_SECONDS = 3
MAX_NAMES = 5


class AlertError(RuntimeError):
    """The message was not sent. Lambda tries twice more."""


def handler(event: dict[str, Any], context: Any) -> dict[str, bool]:
    if "requestPayload" in event:  # the result of a statement function
        return {"sent": _tell_about_statements(event)}
    if event.get("source") == "aws.batch":
        return {"sent": _tell_about_dbt(event["detail"])}
    # An alarm comes through EventBridge, or directly from CloudWatch until Terraform is applied.
    alarm = event["detail"] if "detail" in event else event["alarmData"]
    if DBT_MISSING_ALARM in alarm["alarmName"]:
        text = "dbt_alert_missing"
    elif MISSING_ALARM in alarm["alarmName"]:
        text = "backup_alert_missing"
    else:
        text = "backup_alert_failed"
    # A new alarm finds nothing because there was nothing yet: only what stops coming is news.
    if text != "backup_alert_failed" and alarm.get("previousState", {}).get("value") == "INSUFFICIENT_DATA":
        logger.info("%s has just been created, no message", alarm["alarmName"])
        return {"sent": False}
    token, user_ids = read_parameters()
    _send(token, user_ids[0], get_text(text, LANGUAGE))
    logger.info("Sent a message about %s", alarm["alarmName"])
    return {"sent": True}


def _tell_about_dbt(job: dict[str, Any]) -> bool:
    names = _find_failed_nodes(job)
    if names:
        listed = ", ".join(names[:MAX_NAMES])
        if len(names) > MAX_NAMES:
            listed += get_text("dbt_more_names", LANGUAGE, count=str(len(names) - MAX_NAMES))
        text = get_text("dbt_failed", LANGUAGE, names=listed)
    else:
        text = get_text("dbt_failed_no_names", LANGUAGE)
    token, user_ids = read_parameters()
    _send(token, user_ids[0], text)
    logger.info("Sent a message about a failed dbt job, names: %d", len(names))
    return True


def _find_failed_nodes(job: dict[str, Any]) -> list[str]:
    """Names of the failed checks and models from the job's log. Empty if there are none or it can't be read."""
    try:
        containers = [job.get("container") or {}, *(a.get("container") or {} for a in job.get("attempts", [])[-1:])]
        stream = next((c["logStreamName"] for c in containers if c.get("logStreamName")), None)
        if stream is None:  # the job has not started
            return []
        group = BATCH_LOG_GROUP.format(queue=job["jobQueue"].rsplit("/", 1)[-1])
        config = ClientConfig(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
        logs = boto3.client("logs", config=config)
        deadline = time.monotonic() + LOG_WAIT_SECONDS
        while True:
            events = logs.get_log_events(logGroupName=group, logStreamName=stream)["events"]
            lines = [COLOURS.sub("", event["message"]) for event in events]
            if any(LOG_END in line for line in lines) or time.monotonic() + LOG_PAUSE_SECONDS > deadline:
                break
            time.sleep(LOG_PAUSE_SECONDS)
        # Only the names: the rest of the log may quote the data.
        return list(dict.fromkeys(match[1] for line in lines if (match := FAILED_NODE.match(line))))
    except Exception as e:  # the message matters more than the names
        logger.warning("The log of the dbt job could not be read: %s", type(e).__name__)
        return []


def _tell_about_statements(event: dict[str, Any]) -> bool:
    succeeded = event["requestContext"]["condition"] == "Success"
    # After some failures, e.g. an expired event, there is no payload.
    result = event.get("responsePayload") or {}
    sent = False
    for record in event["requestPayload"].get("Records", []):
        # S3 sends keys URL-encoded.
        bucket, key = record["s3"]["bucket"]["name"], unquote_plus(record["s3"]["object"]["key"])
        name = PurePosixPath(key).stem
        if not succeeded:
            reason = get_text(REASONS.get(result.get("errorType"), "statement_other_error"), LANGUAGE)
            text = get_text("statement_not_loaded", LANGUAGE, name=name, reason=reason)
        elif key in result:
            text = get_text("statement_loaded", LANGUAGE, name=name, rows=str(result[key]))
        else:
            continue  # not a statement
        token, user_ids = read_parameters()
        _send(token, _find_sender(bucket, key, user_ids), text)
        # Without the name: a raw Isracard file has the card number in it.
        logger.info("Sent a message about a statement, loaded: %s", succeeded)
        sent = True
    return sent


def _find_sender(bucket: str, key: str, user_ids: list[int]) -> int:
    """Who sent the file to the bot. The admin if it came from the computer or the sender is not known."""
    try:
        metadata = boto3.client("s3").head_object(Bucket=bucket, Key=key)["Metadata"]
        sender = int(metadata.get(SENDER_METADATA, 0))
    except Exception as e:  # the message matters more than who gets it
        logger.warning("The sender of a statement could not be read: %s", type(e).__name__)
        sender = 0
    return sender if sender in user_ids else user_ids[0]


def _send(token: str, chat_id: int, text: str) -> None:
    try:
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat_id, "text": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
            pass
    except Exception as e:  # the original message may quote the address, and the token is in it
        code = f" {e.code}" if isinstance(e, urllib.error.HTTPError) else ""
        raise AlertError(f"{type(e).__name__}{code}") from None
