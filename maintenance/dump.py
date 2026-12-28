"""Reads a plain-text pg_dump file of the bot's data.

A restore goes through psycopg instead of psql, so that loading, migrating and checking are one transaction.
"""
import re
from dataclasses import dataclass
from decimal import Decimal

from maintenance import BOT_SCHEMAS, BOT_SEQUENCES, BOT_TABLES, LEDGER, RAW_SCHEMA

COPY_START = re.compile(r"COPY (\S+) \((.+)\) FROM stdin;")
OBJECT_HEADER = re.compile(r"-- (?:Data for )?Name: (.+); Type: (.+); Schema: (.+); Owner:.*")
# pg_dump 18 puts these around the script for psql.
PSQL_GUARD = re.compile(r"\\(?:un)?restrict\b")
# The old server's roles do not exist in Neon; everything belongs to the role that restores.
OWNERSHIP = re.compile(r"(?:ALTER .+ OWNER TO|GRANT|REVOKE|ALTER DEFAULT PRIVILEGES) .*;")
# The restore makes the shared schema itself: it may be there already, with the statement tables.
CREATE_RAW_SCHEMA = f"CREATE SCHEMA {RAW_SCHEMA};"


class DumpError(ValueError):
    """The file is not a complete dump of the bot's data. The message quotes no rows."""


@dataclass(frozen=True)
class TableData:
    table: str
    columns: tuple[str, ...]
    copy_sql: str
    rows: tuple[str, ...]  # in COPY's text format


@dataclass(frozen=True)
class Dump:
    """The script in its order: SQL between the tables' rows."""

    parts: tuple[str | TableData, ...]

    @property
    def row_counts(self) -> dict[str, int]:
        return {part.table: len(part.rows) for part in self.parts if isinstance(part, TableData)}

    @property
    def ledger_total(self) -> Decimal:
        """The sum of all operations, counted from the file and not by a database."""
        ledger = next(part for part in self.parts if isinstance(part, TableData) and part.table == LEDGER)
        position = ledger.columns.index("amount")
        amounts = (row.split("\t")[position] for row in ledger.rows)
        return sum((Decimal(amount) for amount in amounts if amount != r"\N"), Decimal(0))


def parse(text: str) -> Dump:
    parts: list[str | TableData] = []
    sql: list[str] = []
    finished = False
    lines = iter(text.split("\n"))  # not splitlines(): a comment may hold other line separators
    for line in lines:
        if start := COPY_START.fullmatch(line):
            parts.append("\n".join(sql))
            sql = []
            rows = []
            for row in lines:
                if row == r"\.":
                    break
                rows.append(row)
            else:
                raise DumpError("The dump is cut off in the middle of a table")
            parts.append(TableData(start[1], tuple(start[2].split(", ")), line, tuple(rows)))
            continue
        if header := OBJECT_HEADER.fullmatch(line):
            _check_object(*header.groups())
        finished = finished or line == "-- PostgreSQL database dump complete"
        if PSQL_GUARD.match(line) or OWNERSHIP.fullmatch(line) or line == CREATE_RAW_SCHEMA:
            continue
        if line.startswith("\\"):
            raise DumpError("The dump has a psql command that is not supported")
        sql.append(line)
    parts.append("\n".join(sql))

    dump = Dump(tuple(parts))
    if not finished:
        raise DumpError("The dump is not complete")
    if not dump.row_counts.get(LEDGER):
        raise DumpError(f"The dump has no rows of {LEDGER}")
    return dump


def _check_object(name: str, kind: str, schema: str) -> None:
    if schema in BOT_SCHEMAS:
        return
    if f"{schema}.{name.split()[0]}" in BOT_TABLES + BOT_SEQUENCES:
        return
    if schema == "-" and kind == "SCHEMA" and name in (*BOT_SCHEMAS, RAW_SCHEMA):
        return
    raise DumpError(f"The dump has more than the bot's data: {kind} {name}, schema {schema}")
