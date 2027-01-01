"""Lambda entry point: a copy of the bot's data in S3, every night and on request.

A copy is one archive in pg_dump's own format, with the row counts and the sum of the operations in the
object's metadata. The same objects are written over and over, the bucket's versioning and lifecycle
rules (terraform/) keep 2 daily and 2 weekly copies. scripts/restore_db.py loads a copy back. An error of
the nightly copy is raised, so Lambda counts the run as failed and the admin gets a message
(maintenance/alert.py).

The bot's /backup calls it with {"manual": true}. That copy has an object of its own, so it never pushes
out a nightly one, and its failure is an answer: the bot passes it on.
"""
import logging
import re
import tempfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import boto3
import psycopg
from psycopg.conninfo import make_conninfo

from bot.config import Config
from maintenance import BOT_SCHEMAS, BOT_SEQUENCES, BOT_TABLES, LEDGER
from maintenance.contents import Contents, read_contents
from maintenance.tools import CONNECT_TIMEOUT_SECONDS, ToolError, run_tool

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

DAILY_KEY = "backups/bot_daily.dump"
WEEKLY_KEY = "backups/bot_weekly.dump"
MANUAL_KEY = "backups/bot_manual.dump"
WEEKLY_DAY = 6  # Sunday
# A line of `pg_restore --list`: numbers, the kind in capitals, the schema, the name, the owner.
LISTED_OBJECT = re.compile(r"\d+; \d+ \d+ ([A-Z ]+) (\S+) (\S+).*")


class BackupError(RuntimeError):
    """No copy was written, the previous ones are untouched."""


@lru_cache(maxsize=1)
def get_client() -> Any:
    return boto3.client("s3")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if event.get("manual"):
        try:
            _copy_to([MANUAL_KEY])
        except Exception:
            logger.exception("The requested copy failed")
            return {"ok": False}
        return {"ok": True}
    keys = [DAILY_KEY]
    if datetime.now(timezone.utc).weekday() == WEEKLY_DAY:
        keys.append(WEEKLY_KEY)
    return {"keys": keys, "rows": _copy_to(keys)}


def _copy_to(keys: list[str]) -> int:
    """Returns the number of rows in the copy."""
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "bot.dump"
        contents = create_archive(Config.direct_db_conninfo(), file)
        # A broken or empty copy must not push out a good one.
        if not contents.row_counts[LEDGER]:
            raise BackupError(f"{LEDGER} has no rows")
        body = file.read_bytes()
    rows = sum(contents.row_counts.values())
    for key in keys:
        get_client().put_object(Bucket=Config.LANDING_BUCKET, Key=key, Body=body, Metadata=contents.to_metadata())
        # terraform/ counts the lines about the daily copy: without a new one an alarm goes off.
        logger.info("Wrote %s: %d rows, %d bytes", key, rows, len(body))
    return rows


def create_archive(conninfo: str, file: Path) -> Contents:
    """Writes the bot's data to the file, checks it and returns what is in it."""
    conninfo = make_conninfo(conninfo, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    # Only tables, with what belongs to them: pg_dump ignores --schema when it gets --table.
    # A table that is not there yet is left out: the deploy updates this code before it migrates.
    tables = [f"--table={name}" for name in (*(f"{schema}.*" for schema in BOT_SCHEMAS), *BOT_TABLES)]
    try:
        with psycopg.connect(conninfo) as conn:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            # pg_dump sees the same data that is counted here.
            snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            contents = read_contents(conn)
            run_tool(
                "pg_dump", "--format=custom", "--no-owner", "--no-privileges", f"--snapshot={snapshot}", *tables,
                f"--file={file}", conninfo=conninfo,
            )
        check_archive(file)
    except psycopg.Error as e:
        raise BackupError(f"{type(e).__name__} {e.sqlstate or ''}".strip()) from None
    except ToolError as e:
        raise BackupError(str(e)) from None
    return contents


def check_archive(file: Path) -> None:
    """Raises ToolError if the archive cannot be read to its end, BackupError if it has more than the bot's data."""
    run_tool("pg_restore", "--file=/dev/null", str(file))
    for line in run_tool("pg_restore", "--list", str(file)).splitlines():
        if not line or line.startswith(";"):
            continue
        listed = LISTED_OBJECT.fullmatch(line)
        if not listed or not (listed[2] in BOT_SCHEMAS or f"{listed[2]}.{listed[3]}" in BOT_TABLES + BOT_SEQUENCES):
            raise BackupError(f"The archive has more than the bot's data: {line}")
