"""Loads a dump of the bot's data into a database, next to the tables that are not the bot's.

Everything is one transaction: loading, migrations and checks. On any error nothing changes.
"""
from dataclasses import dataclass
from decimal import Decimal

import psycopg
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from bot.db_migrate import build_database_url, migrate
from maintenance import BOT_SCHEMAS, BOT_SEQUENCES, BOT_TABLES, LEDGER, RAW_SCHEMA
from maintenance.dump import Dump


class RestoreError(RuntimeError):
    """Nothing was changed in the database."""


@dataclass(frozen=True)
class Report:
    row_counts: dict[str, int]  # after the migrations
    ledger_total: Decimal


def restore(conninfo: str, dump: Dump, *, replace: bool = False) -> Report:
    """Raises RestoreError if the bot's data is already there and replace is not set, or if a check fails."""
    engine = create_engine(build_database_url(conninfo), poolclass=NullPool)
    try:
        with engine.begin() as connection:
            conn = connection.connection.driver_connection
            others = _other_relations(conn)
            if has_bot_data(conn):
                if not replace:
                    raise RestoreError("The database already has the bot's data")
                conn.execute(_drop_sql())
            _load(conn, dump)

            loaded = _row_counts(conn)
            _check("Rows after loading", dump.row_counts, loaded)
            _check("Total after loading", dump.ledger_total, _ledger_total(conn))

            migrate(connection, create=False)

            migrated = _row_counts(conn)
            _check("Operations after the migrations", loaded[LEDGER], migrated[LEDGER])
            _check("Total after the migrations", dump.ledger_total, _ledger_total(conn))
            _check("Tables that are not the bot's", others, _other_relations(conn))
            return Report(migrated, _ledger_total(conn))
    finally:
        engine.dispose()


def has_bot_data(conn: psycopg.Connection) -> bool:
    row = conn.execute(
        "SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = ANY(%s)) "
        "OR EXISTS (SELECT FROM unnest(%s::text[]) name WHERE to_regclass(name) IS NOT NULL)",
        (list(BOT_SCHEMAS), list(BOT_TABLES)),
    ).fetchone()
    return row[0]


def _drop_sql() -> sql.Composed:
    """The schema raw stays, and without CASCADE nothing that is not the bot's can go with its tables."""
    drops = [sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE;").format(sql.Identifier(name)) for name in BOT_SCHEMAS]
    tables = sql.SQL(", ").join(sql.Identifier(*name.split(".")) for name in BOT_TABLES)
    drops.append(sql.SQL("DROP TABLE IF EXISTS {};").format(tables))
    return sql.Composed(drops)


def _load(conn: psycopg.Connection, dump: Dump) -> None:
    conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(RAW_SCHEMA)))
    for part in dump.parts:
        if isinstance(part, str):
            conn.execute(part)
        else:
            with conn.cursor().copy(part.copy_sql) as copy:
                for row in part.rows:
                    copy.write(row + "\n")
    conn.execute("RESET ALL")  # the dump empties search_path


def _row_counts(conn: psycopg.Connection) -> dict[str, int]:
    tables = conn.execute(
        "SELECT schemaname, tablename FROM pg_tables WHERE schemaname = ANY(%s) OR schemaname || '.' || tablename = ANY(%s)",
        (list(BOT_SCHEMAS), list(BOT_TABLES)),
    ).fetchall()
    query = sql.SQL("SELECT count(*) FROM {}")
    return {
        ".".join(table): conn.execute(query.format(sql.Identifier(*table))).fetchone()[0] for table in sorted(tables)
    }


def _ledger_total(conn: psycopg.Connection) -> Decimal:
    query = sql.SQL("SELECT coalesce(sum(amount), 0) FROM {}").format(sql.Identifier(*LEDGER.split(".")))
    return conn.execute(query).fetchone()[0]


def _other_relations(conn: psycopg.Connection) -> set[str]:
    """Tables, views and sequences outside the bot's data. Dropping a schema could take a dependent view along."""
    rows = conn.execute(
        "SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f') AND n.nspname <> 'information_schema' "
        "AND n.nspname !~ '^pg_' AND n.nspname <> ALL(%s) AND n.nspname || '.' || c.relname <> ALL(%s)",
        (list(BOT_SCHEMAS), [*BOT_TABLES, *BOT_SEQUENCES]),
    ).fetchall()
    return {name for (name,) in rows}


def _check(what: str, expected: object, actual: object) -> None:
    if expected != actual:
        raise RestoreError(f"{what} do not match: expected {expected}, got {actual}")
