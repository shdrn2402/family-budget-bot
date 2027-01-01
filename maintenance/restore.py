"""Loads a copy of the bot's data into a database, next to the tables that are not the bot's.

psql loads and checks it in one transaction: on any error nothing changes. The migrations follow in their own.
"""
import gzip
import json
import tempfile
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from bot.db_migrate import build_database_url, migrate
from maintenance import BOT_SCHEMAS, BOT_SEQUENCES, BOT_TABLES, LEDGER, RAW_SCHEMA
from maintenance.backup import check_archive
from maintenance.contents import Contents, read_contents
from maintenance.tools import CONNECT_TIMEOUT_SECONDS, run_tool

ARCHIVE_START = b"PGDMP"
GZIP_START = b"\x1f\x8b"
SCRIPT_END = b"-- PostgreSQL database dump complete"

# Tables, views and sequences outside the bot's data. Dropping a schema could take a dependent view along.
OTHER_RELATIONS = sql.SQL(
    "SELECT n.nspname || '.' || c.relname AS name FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') AND n.nspname <> 'information_schema' "
    "AND n.nspname !~ '^pg_' AND n.nspname <> ALL({schemas}) AND n.nspname || '.' || c.relname <> ALL({relations})"
).format(schemas=sql.Literal(list(BOT_SCHEMAS)), relations=sql.Literal([*BOT_TABLES, *BOT_SEQUENCES]))

# What this transaction has written to them. A plain SQL copy could hold rows of any table.
WRITTEN_RELATIONS = sql.SQL(
    "SELECT FROM pg_catalog.pg_stat_xact_user_tables WHERE n_tup_ins + n_tup_upd + n_tup_del > 0 "
    "AND schemaname !~ '^pg_' AND schemaname <> ALL({schemas}) AND schemaname || '.' || relname <> ALL({tables})"
).format(schemas=sql.Literal(list(BOT_SCHEMAS)), tables=sql.Literal(list(BOT_TABLES)))

CHECKS = sql.SQL(
    """
DO $check$
DECLARE
    expected jsonb := {counts};
    expected_total numeric := {total};
    actual jsonb := '{{}}';
    actual_total numeric;
    found record;
    rows bigint;
BEGIN
    FOR found IN
        SELECT schemaname, tablename FROM pg_catalog.pg_tables
        WHERE schemaname = ANY({schemas}) OR schemaname || '.' || tablename = ANY({tables})
    LOOP
        EXECUTE format('SELECT count(*) FROM %I.%I', found.schemaname, found.tablename) INTO rows;
        actual := actual || jsonb_build_object(found.schemaname || '.' || found.tablename, rows);
    END LOOP;
    SELECT coalesce(sum(amount), 0) INTO actual_total FROM {ledger};
    IF expected IS NULL AND (actual ->> {ledger_name})::bigint = 0 THEN
        RAISE EXCEPTION 'The copy has no operations';
    END IF;
    IF actual <> expected THEN
        RAISE EXCEPTION 'The row counts do not match: expected %, got %', expected, actual;
    END IF;
    IF actual_total <> expected_total THEN
        RAISE EXCEPTION 'The sum of the operations does not match: expected %, got %', expected_total, actual_total;
    END IF;
    IF EXISTS ((TABLE pg_temp.others_before EXCEPT {others}) UNION ALL ({others} EXCEPT TABLE pg_temp.others_before)) THEN
        RAISE EXCEPTION 'Tables or views that are not the bot''s would change';
    END IF;
    IF EXISTS ({written}) THEN
        RAISE EXCEPTION 'Rows that are not the bot''s would change';
    END IF;
END
$check$;
"""
)


class RestoreError(RuntimeError):
    """Nothing was changed in the database."""


class MigrationsFailedError(RuntimeError):
    """The data is loaded and checked, only its schema is not at the latest revision."""


def restore(conninfo: str, file: Path, expected: Contents | None, *, replace: bool = False) -> Contents:
    """Returns what is there after the migrations. Without expected numbers there is nothing to compare with.

    Raises RestoreError if the bot's data is already there and replace is not set, or if the file is not usable,
    ToolError if the file cannot be read or loaded, or a check fails.
    """
    conninfo = make_conninfo(conninfo, connect_timeout=CONNECT_TIMEOUT_SECONDS)
    with psycopg.connect(conninfo) as conn:
        if not replace and has_bot_data(conn):
            raise RestoreError("The database already has the bot's data")
    with tempfile.TemporaryDirectory() as folder:
        before, data, after = (Path(folder) / name for name in ("before.sql", "data.sql", "after.sql"))
        has_schemas = _write_script(file, data)
        before.write_text(_prepare_sql(replace=replace, create_schemas=not has_schemas), encoding="utf-8")
        after.write_text(_check_sql(expected), encoding="utf-8")
        # Terse messages: the details of an error may quote a row.
        run_tool(
            "psql", "--no-psqlrc", "--quiet", "--single-transaction", "--set=ON_ERROR_STOP=1", "--set=VERBOSITY=terse",
            "--output=/dev/null", f"--file={before}", f"--file={data}", f"--file={after}", conninfo=conninfo,
        )
    try:
        return _migrate(conninfo)
    except Exception as e:
        raise MigrationsFailedError("The migrations failed") from e


def has_bot_data(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = ANY(%s)) "
        "OR EXISTS (SELECT FROM unnest(%s::text[]) name WHERE to_regclass(name) IS NOT NULL)",
        (list(BOT_SCHEMAS), list(BOT_TABLES)),
    ).fetchone()
    return row[0]


def _write_script(file: Path, script: Path) -> bool:
    """Turns the copy into SQL. Returns whether the SQL creates the bot's schemas itself, as the older copies do."""
    data = file.read_bytes()
    if data.startswith(ARCHIVE_START):
        check_archive(file)
        run_tool("pg_restore", "--no-owner", "--no-privileges", f"--file={script}", str(file))
        return False
    if data.startswith(GZIP_START):
        try:
            data = gzip.decompress(data)
        except (EOFError, OSError):
            raise RestoreError("The file is damaged") from None
    # psql would take a cut off table for a complete one.
    if SCRIPT_END not in data[-300:]:
        raise RestoreError("The file is not a complete copy")
    script.write_bytes(data)
    return True


def _prepare_sql(*, replace: bool, create_schemas: bool) -> str:
    """The schema raw stays, and without CASCADE nothing that is not the bot's can go with its tables."""
    statements = [sql.SQL("CREATE TEMPORARY TABLE others_before AS {};").format(OTHER_RELATIONS)]
    if replace:
        statements += [
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE;").format(sql.Identifier(name)) for name in BOT_SCHEMAS
        ]
        tables = sql.SQL(", ").join(sql.Identifier(*name.split(".")) for name in BOT_TABLES)
        statements.append(sql.SQL("DROP TABLE IF EXISTS {};").format(tables))
    statements.append(sql.SQL("CREATE SCHEMA IF NOT EXISTS {};").format(sql.Identifier(RAW_SCHEMA)))
    if create_schemas:
        statements += [sql.SQL("CREATE SCHEMA {};").format(sql.Identifier(name)) for name in BOT_SCHEMAS]
    return sql.SQL("\n").join(statements).as_string(None)


def _check_sql(expected: Contents | None) -> str:
    return CHECKS.format(
        counts=sql.Literal(json.dumps(expected.row_counts) if expected else None),
        total=sql.Literal(expected.ledger_total if expected else None),
        schemas=sql.Literal(list(BOT_SCHEMAS)),
        tables=sql.Literal(list(BOT_TABLES)),
        ledger=sql.Identifier(*LEDGER.split(".")),
        ledger_name=sql.Literal(LEDGER),
        others=OTHER_RELATIONS,
        written=WRITTEN_RELATIONS,
    ).as_string(None)


def _migrate(conninfo: str) -> Contents:
    engine = create_engine(build_database_url(conninfo), poolclass=NullPool)
    try:
        with engine.begin() as connection:
            conn = connection.connection.driver_connection
            loaded = read_contents(conn)
            migrate(connection, create=False)
            migrated = read_contents(conn)
            if (loaded.row_counts[LEDGER], loaded.ledger_total) != (migrated.row_counts[LEDGER], migrated.ledger_total):
                raise RestoreError("The migrations would change the operations")
            return migrated
    finally:
        engine.dispose()
