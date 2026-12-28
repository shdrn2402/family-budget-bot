"""Lambda entry point: a copy of the bot's data in S3, every night and on request.

The same objects are written over and over, the bucket's versioning and lifecycle rules (terraform/) keep
2 daily and 2 weekly copies. scripts/restore_db.py loads a copy back. An error of the nightly copy is
raised, so Lambda counts the run as failed and the admin gets a message (maintenance/alert.py).

The bot's /backup calls it with {"manual": true}. That copy has an object of its own, so it never pushes
out a nightly one, and its failure is an answer: the bot passes it on.
"""
import gzip
import logging
import os
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

import boto3
import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from bot.config import Config
from maintenance import BOT_SCHEMAS, BOT_TABLES, dump

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

DAILY_KEY = "backups/bot_daily.sql.gz"
WEEKLY_KEY = "backups/bot_weekly.sql.gz"
MANUAL_KEY = "backups/bot_manual.sql.gz"
WEEKLY_DAY = 6  # Sunday
CONNECT_TIMEOUT_SECONDS = 30  # Neon needs a moment to wake up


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
    text = create_dump(Config.direct_db_conninfo())
    # A broken or empty copy must not push out a good one.
    rows = dump.parse(text).row_counts
    body = gzip.compress(text.encode())
    for key in keys:
        get_client().put_object(Bucket=Config.LANDING_BUCKET, Key=key, Body=body)
        # terraform/ counts the lines about the daily copy: without a new one an alarm goes off.
        logger.info("Wrote %s: %d rows, %d bytes", key, sum(rows.values()), len(body))
    return sum(rows.values())


def create_dump(conninfo: str) -> str:
    """The bot's schemas and its tables in other schemas, as one plain-text script."""
    conninfo = make_conninfo(conninfo, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    try:
        with psycopg.connect(conninfo) as conn:
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            # pg_dump cannot take whole schemas and single tables in one run. Two runs see the same data.
            # A table that is not there yet is left out: the deploy updates this code before it migrates.
            snapshot = conn.execute("SELECT pg_export_snapshot()").fetchone()[0]
            schemas = [f"--schema={name}" for name in BOT_SCHEMAS]
            tables = [f"--table={name}" for name in BOT_TABLES]
            return _pg_dump(conninfo, snapshot, *schemas) + _pg_dump(conninfo, snapshot, *tables)
    except psycopg.Error as e:
        raise BackupError(f"{type(e).__name__} {e.sqlstate or ''}".strip()) from None


def _pg_dump(conninfo: str, snapshot: str, *what: str) -> str:
    parts = conninfo_to_dict(conninfo)
    password = str(parts.pop("password", ""))
    result = subprocess.run(
        [_pg_dump_path(), "--no-owner", "--no-privileges", f"--snapshot={snapshot}", *what,
         f"--dbname={make_conninfo(**parts)}"],
        env=_environment() | {"PGPASSWORD": password}, capture_output=True, text=True, encoding="utf-8",
    )
    if result.returncode:
        message = result.stderr.strip()
        for name in ("host", "hostaddr", "user", "dbname"):
            if value := parts.get(name):
                message = message.replace(str(value), f"<{name}>")
        raise BackupError(f"pg_dump failed: {message}")
    return result.stdout


def _pg_dump_path() -> str:
    """maintenance/build_lambda.sh puts pg_dump into the package; elsewhere PG_DUMP or the installed one is used."""
    packaged = _packaged_folder() / "pg_dump"
    return str(packaged) if packaged.exists() else os.environ.get("PG_DUMP", "pg_dump")


def _environment() -> dict[str, str]:
    """pg_dump gets no AWS keys, and finds the libraries it was packaged with."""
    kept = {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}
    if (folder := _packaged_folder()).exists():
        kept["LD_LIBRARY_PATH"] = str(folder / "lib")
    return kept


def _packaged_folder() -> Path:
    return Path(__file__).resolve().parent.parent / "pg"
