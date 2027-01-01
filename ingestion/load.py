"""Lambda entry point: a new or replaced anonymized copy in S3 -> its rows in PostgreSQL.

The rows of a file are replaced in one transaction, so a second run is safe and a failed run
leaves the previous rows. Any error is raised, so Lambda counts the run as failed and retries it.
The logs hold no statement values and no connection details.
"""

import io
import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import boto3
import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg import sql

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

COPY_KEY = re.compile(r"anonymized/source=(bit|isracard|leumi)/([^/]+)\.parquet")
CREATE_TABLES = Path(__file__).with_name("create_tables.sql")
CONNECT_TIMEOUT_SECONDS = 15  # Neon needs a moment to wake up


class LoadError(RuntimeError):
    """The copy was not loaded. The original message is left out: it may quote a row or the host."""


@lru_cache(maxsize=1)
def get_client() -> Any:
    return boto3.client("s3")


@lru_cache(maxsize=1)
def read_parameter(name: str) -> str:
    """As in bot/parameters.py, which is not in this package. A failed read is not kept."""
    answer = boto3.client("ssm").get_parameter(Name=name, WithDecryption=True)
    return answer["Parameter"]["Value"].strip()


def get_database_url() -> str:
    """In AWS the connection string is in the Parameter Store, elsewhere in the setting itself."""
    if name := os.environ.get("NEON_URL_PARAMETER"):
        return read_parameter(name)
    return os.environ["NEON_DATABASE_URL"]


def handler(event: dict[str, Any], context: Any) -> dict[str, int]:
    """The loaded copies and their numbers of rows, for the message in Telegram (maintenance/alert.py)."""
    loaded = {}
    for record in event["Records"]:
        # S3 sends keys URL-encoded.
        key = unquote_plus(record["s3"]["object"]["key"])
        count = process(record["s3"]["bucket"]["name"], key)
        if count is not None:
            loaded[key] = count
    return loaded


def process(bucket: str, key: str) -> int | None:
    """The number of loaded rows, or None if the object is not a statement copy."""
    match = COPY_KEY.fullmatch(key)
    if match is None:
        logger.warning("Ignored an object that is not a statement copy")
        return None
    source, file_name = match[1], match[2]
    try:
        with psycopg.connect(get_database_url(), connect_timeout=CONNECT_TIMEOUT_SECONDS) as conn:
            create_tables(conn)
            with conn.transaction():
                # Before reading the file: of two overlapping runs, the last one reads the newest copy.
                _lock(conn, key)
                data = get_client().get_object(Bucket=bucket, Key=key)["Body"].read()
                count = replace_rows(conn, source, file_name, pq.read_table(io.BytesIO(data)))
    except Exception as e:
        logger.error("Not loaded: %s", key)
        code = getattr(e, "sqlstate", None)
        raise LoadError(f"{type(e).__name__} {code}" if code else type(e).__name__) from None
    logger.info("Loaded %s: %d rows", key, count)
    return count


def create_tables(conn: psycopg.Connection) -> None:
    with conn.transaction():
        # Two first runs at once would both try to create the tables, and one would fail.
        _lock(conn, CREATE_TABLES.name)
        conn.execute(CREATE_TABLES.read_bytes())


def replace_rows(conn: psycopg.Connection, source: str, file_name: str, rows: pa.Table) -> int:
    """Deletes the file's rows and writes the new ones. The caller owns the transaction."""
    if set(rows["file_name"].to_pylist()) != {file_name}:
        raise ValueError("The rows do not belong to this file")
    if source != "isracard":
        rows = rows.drop_columns("card_owner")  # always empty: these files are not about one card
    table = sql.Identifier("raw", f"raw_{source}")
    conn.execute(sql.SQL("DELETE FROM {} WHERE file_name = %s").format(table), (file_name,))
    columns = sql.SQL(", ").join(map(sql.Identifier, rows.column_names))
    with conn.cursor().copy(sql.SQL("COPY {} ({}) FROM STDIN").format(table, columns)) as copy:
        for row in rows.to_pylist():
            copy.write_row(tuple(row.values()))
    return rows.num_rows


def _lock(conn: psycopg.Connection, name: str) -> None:
    """Held until the end of the transaction."""
    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (name,))
