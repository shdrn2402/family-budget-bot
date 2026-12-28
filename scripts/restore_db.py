"""Loads a dump of the bot's data into its database, then applies the migrations.

The bot's data is the schemas app and budget and the tables raw.raw_bot and raw.raw_bot_actions.

Works for a nightly copy from S3 (.sql.gz), a plain dump (.sql) and a custom-format one (.dump, needs pg_restore).
The first use is the move from the old server to Neon. The statement tables in the schema raw are not touched.

Everything is one transaction. The row counts of every table and the sum of the operations are compared
with the file; if anything differs, nothing changes. Existing bot data is replaced only with --replace.

The target is NEON_DATABASE_URL, or DB_* when it is not set.

    uv run python scripts/restore_db.py bot_daily.sql.gz [--replace]
"""
import argparse
import gzip
import subprocess
import sys
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # the repo root

from bot.config import Config  # noqa: E402
from maintenance.dump import DumpError, parse  # noqa: E402
from maintenance.restore import RestoreError, restore  # noqa: E402


def read_dump(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith(b"\x1f\x8b"):
        data = gzip.decompress(data)
    if data.startswith(b"PGDMP"):
        command = ["pg_restore", "--no-owner", "--no-privileges", "--file=-"]
        result = subprocess.run(command, input=data, capture_output=True)
        if result.returncode:
            raise DumpError(f"pg_restore cannot read the file: {result.stderr.decode(errors='replace').strip()}")
        data = result.stdout
    return data.decode("utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path, help="the dump: .sql, .sql.gz or .dump")
    parser.add_argument("--replace", action="store_true", help="delete the bot's data that is already there")
    args = parser.parse_args()

    conninfo = Config.direct_db_conninfo()
    target = conninfo_to_dict(conninfo)
    try:
        dump = parse(read_dump(args.file))
        print(f"File: {args.file}")
        _print_counts(dump.row_counts)
        print(f"  sum of operations: {dump.ledger_total}")
        print(f"Target: database '{target.get('dbname')}' on {target.get('host')}")
        if args.replace:
            print("The bot's data in it will be DELETED and replaced with the file.")
        if input("Type the database name to continue: ") != target.get("dbname"):
            raise SystemExit("Aborted, nothing changed.")
        report = restore(conninfo, dump, replace=args.replace)
    except (DumpError, RestoreError) as e:
        hint = " Use --replace to delete it first." if "already has" in str(e) else ""
        raise SystemExit(f"Error: {e}.{hint} Nothing was changed.") from None
    except (psycopg.Error, SQLAlchemyError) as e:
        cause = getattr(e, "orig", None) or e
        diag = getattr(cause, "diag", None)  # the detail, which may quote a row, is left out
        raise SystemExit(
            f"Database error: {(diag and diag.message_primary) or type(cause).__name__}. Nothing was changed."
        ) from None
    print("Done, everything matches the file. After the migrations:")
    _print_counts(report.row_counts)
    print(f"  sum of operations: {report.ledger_total}")


def _print_counts(counts: dict[str, int]) -> None:
    for table, count in counts.items():
        print(f"  {table}: {count}")


if __name__ == "__main__":
    main()
