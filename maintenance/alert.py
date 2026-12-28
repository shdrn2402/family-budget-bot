"""Lambda entry point: tells in Telegram that the nightly copy failed or was not made, and whether a
statement was loaded.

CloudWatch alarms call it about the copy, and the statement functions pass it their results (terraform/).
The message about the copy goes to the admin, the one about a statement to who sent the file. It needs
neither the database nor the bot's own function, so it works when they do not.
"""
import json
import logging
import urllib.error
import urllib.request
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import unquote_plus

import boto3

from bot.config import SENDER_METADATA
from bot.parameters import read_parameters
from bot.texts import get_text

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MISSING_ALARM = "backup-bot-missing"  # a part of the alarm's name in terraform/locals.tf
LANGUAGE = "ru"  # neither an alarm nor a file says which language the reader has
# The errors of ingestion/handler.py and ingestion/load.py. The error's own text is not shown.
REASONS = {
    "UnknownCardError": "statement_unknown_card",
    "EmptyStatementError": "statement_empty",
    "UnreadableStatementError": "statement_unreadable",
    "LoadError": "statement_not_written",
}
TIMEOUT_SECONDS = 10


class AlertError(RuntimeError):
    """The message was not sent. Lambda tries twice more."""


def handler(event: dict[str, Any], context: Any) -> dict[str, bool]:
    if "requestPayload" in event:  # the result of a statement function
        return {"sent": _tell_about_statements(event)}
    alarm = event["alarmData"]
    is_missing = MISSING_ALARM in alarm["alarmName"]
    # A new alarm finds no copy because there was none yet: only a copy that stops coming is news.
    if is_missing and alarm.get("previousState", {}).get("value") == "INSUFFICIENT_DATA":
        logger.info("%s has just been created, no message", alarm["alarmName"])
        return {"sent": False}
    token, user_ids = read_parameters()
    _send(token, user_ids[0], get_text("backup_alert_missing" if is_missing else "backup_alert_failed", LANGUAGE))
    logger.info("Sent a message about %s", alarm["alarmName"])
    return {"sent": True}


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
