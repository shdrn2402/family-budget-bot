"""Lambda entry point: a new or replaced raw statement in S3 -> its anonymized copy.

Any error is raised, so Lambda counts the run as failed and retries it. A second run for the
same file is safe: it writes the same copy again. The logs hold no card numbers or amounts.
"""

import logging
import os
import re
from functools import lru_cache
from typing import Any
from urllib.parse import unquote_plus

import boto3

from ingestion.anonymize import ISRACARD_FILE_NAME, UnknownCardError, anonymize, parse_card_owners
from ingestion.copy import EmptyStatementError, build_copy_key, to_parquet

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

SENDER_METADATA = "sender-id"  # who sent the file to the bot; the same name is in bot/config.py
RAW_KEY = re.compile(r"source=(bit|isracard|leumi)/([^/]+)")


class UnreadableStatementError(ValueError):
    """The file could not be read. The original message is left out: it may quote the file."""


@lru_cache(maxsize=1)
def get_client() -> Any:
    return boto3.client("s3")


def handler(event: dict[str, Any], context: Any) -> None:
    for record in event["Records"]:
        # S3 sends keys URL-encoded.
        process(record["s3"]["bucket"]["name"], unquote_plus(record["s3"]["object"]["key"]))


def process(bucket: str, key: str) -> None:
    match = RAW_KEY.fullmatch(key)
    if match is None:
        logger.warning("Ignored an object that is not a raw statement")
        return
    source, file_name = match[1], match[2]
    owners = parse_card_owners(os.environ["CARD_OWNERS"])
    raw = get_client().get_object(Bucket=bucket, Key=key)
    data = raw["Body"].read()
    # A file from the computer has no sender.
    metadata = {name: value for name, value in raw["Metadata"].items() if name == SENDER_METADATA}
    try:
        copy = anonymize(source, file_name, data, owners)
        body = to_parquet(copy)
    except (UnknownCardError, EmptyStatementError):
        logger.error("No copy written for %s", _safe_name(source, file_name))
        raise
    except Exception as e:
        logger.error("No copy written for %s", _safe_name(source, file_name))
        raise UnreadableStatementError(type(e).__name__) from None
    copy_key = build_copy_key(source, copy.name)
    get_client().put_object(Bucket=bucket, Key=copy_key, Body=body, Metadata=metadata)
    logger.info("Wrote %s: %d rows", copy_key, len(copy.statement.rows))


def _safe_name(source: str, file_name: str) -> str:
    """The raw file name for the logs, without the card number."""
    if source != "isracard":
        return f"{source}/{file_name}"
    match = ISRACARD_FILE_NAME.fullmatch(file_name)
    return f"{source}/****{match[2]}" if match else f"{source}/(unexpected file name)"
