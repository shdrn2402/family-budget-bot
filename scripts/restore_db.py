"""Loads a copy of the bot's data into a database, then applies the migrations.

The bot's data is the schemas app and budget and the tables raw.raw_bot and raw.raw_bot_actions.
The statement tables in the schema raw are not touched.

The copy comes from S3 (--s3-key) or from a local file. Its row counts and the sum of its operations are
compared with the loaded ones in the same transaction; if anything differs, nothing changes. The numbers are in
the metadata of the object in S3, or next to a local file, in <file>.json. The older copies (.sql.gz) have none.

Existing bot data is replaced only with --replace, and saved to backups/ first.

AWS keys in .env win over the profile in use, and they may not be allowed to read the copies: name a profile
that is with --aws-profile.

The target host must be named. The user, the password and the database come from NEON_DATABASE_URL, or from
DB_* when it is not set; the host in them is not used.

    uv run python scripts/restore_db.py --host ep-....aws.neon.tech --s3-key backups/bot_daily.dump [--replace]
    uv run python scripts/restore_db.py --host ep-....aws.neon.tech --file backups/....dump [--replace]
"""
import argparse
import json
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import boto3
import psycopg
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.conninfo import conninfo_to_dict, make_conninfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bot.config import Config, without_pooler  # noqa: E402
from maintenance.backup import BackupError, create_archive  # noqa: E402
from maintenance.contents import Contents  # noqa: E402
from maintenance.restore import MigrationsFailedError, RestoreError, has_bot_data, restore  # noqa: E402
from maintenance.tools import ToolError  # noqa: E402

SAVED_COPIES = ROOT / "backups"  # not in git


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--s3-key", help="a copy in the bucket, such as backups/bot_daily.dump")
    source.add_argument("--file", type=Path, help="a local copy made by maintenance/backup.py: .dump or .sql.gz")
    parser.add_argument("--version-id", help="an older version of the object in S3")
    parser.add_argument("--aws-profile", help="the profile of ~/.aws that may read the copies in S3")
    parser.add_argument("--host", required=True, help="the database server to restore into")
    parser.add_argument("--replace", action="store_true", help="delete the bot's data that is already there")
    parser.add_argument(
        "--allow-unsaved", action="store_true", help="replace the data even if it cannot be saved to a file first"
    )
    args = parser.parse_args()
    if args.version_id and not args.s3_key:
        parser.error("--version-id needs --s3-key")

    with tempfile.TemporaryDirectory() as folder:
        try:
            file = args.file
            if file:
                expected = _read_numbers(file)
            else:
                file = Path(folder) / "copy"
                expected = _download(args.s3_key, args.version_id, args.aws_profile, file)
            _restore(args, file, expected)
        except (RestoreError, BackupError, ToolError) as e:
            hint = " Use --replace to delete it first." if "already has" in str(e) else ""
            raise SystemExit(f"Error: {e}.{hint} Nothing was changed.") from None
        except (BotoCoreError, ClientError) as e:
            raise SystemExit(f"The copy was not read from S3: {e}. Nothing was changed.") from None
        except OSError as e:
            raise SystemExit(f"Cannot use {e.filename}: {e.strerror}. Nothing was changed.") from None
        except psycopg.Error as e:
            raise SystemExit(f"Database error: {_describe(e)}. Nothing was changed.") from None
        except MigrationsFailedError as e:
            raise SystemExit(
                f"The data is loaded and checked, but the migrations after it failed: {_describe(e.__cause__)}. "
                "The tables are as they were in the copy. Fix the cause and run the same command with --replace."
            ) from None


def _restore(args: argparse.Namespace, file: Path, expected: Contents | None) -> None:
    settings = conninfo_to_dict(Config.direct_db_conninfo())
    settings.pop("hostaddr", None)  # it would win over the host
    conninfo = without_pooler(make_conninfo(**settings | {"host": args.host}))
    target = conninfo_to_dict(conninfo)
    host = str(target["host"])
    print(f"Copy: {args.s3_key or args.file}")
    if expected:
        _print_contents(expected)
    else:
        print("  This copy has no row counts with it, so there is nothing to compare the result with.")
    print(f"Target: database '{target.get('dbname')}' on {host}")
    if args.replace:
        print("The bot's data in it will be DELETED and replaced with the copy.")
    if input("Type the host, or its first part, to continue: ").strip() not in (host, host.split(".")[0]):
        raise SystemExit("Aborted, nothing changed.")

    if args.replace:
        _save_current(conninfo, host, allow_unsaved=args.allow_unsaved)
    restored = restore(conninfo, file, expected, replace=args.replace)
    print("Done, everything matches the copy." if expected else "Done. Nothing to compare with, check the numbers yourself.")
    print("After the migrations:")
    _print_contents(restored)


def _download(key: str, version_id: str | None, profile: str | None, file: Path) -> Contents | None:
    version = {"VersionId": version_id} if version_id else {}
    client = boto3.Session(profile_name=profile).client("s3")  # a named profile wins over keys in the environment
    answer = client.get_object(Bucket=Config.LANDING_BUCKET, Key=key, **version)
    file.write_bytes(answer["Body"].read())
    return Contents.from_metadata(answer["Metadata"])


def _save_current(conninfo: str, host: str, *, allow_unsaved: bool) -> None:
    with psycopg.connect(conninfo) as conn:
        if not has_bot_data(conn):
            return
    SAVED_COPIES.mkdir(mode=0o700, exist_ok=True)
    file = SAVED_COPIES / f"before_restore_{host.split('.')[0]}_{datetime.now():%Y%m%d_%H%M%S}.dump"
    numbers = _numbers_file(file)
    for path in (file, numbers):
        path.touch(mode=0o600, exist_ok=False)  # before the data is in it
    try:
        contents = create_archive(conninfo, file)
        numbers.write_text(json.dumps(contents.to_metadata()), encoding="utf-8")
    except BackupError as e:
        for path in (file, numbers):
            path.unlink()
        if not allow_unsaved:
            raise BackupError(f"The current data was not saved: {e}. --allow-unsaved goes on without it") from None
        print(f"The current data was NOT saved: {e}")
    else:
        print(f"The current data is saved in {file}")


def _numbers_file(file: Path) -> Path:
    return file.with_name(f"{file.name}.json")


def _read_numbers(file: Path) -> Contents | None:
    numbers = _numbers_file(file)
    return Contents.from_metadata(json.loads(numbers.read_text(encoding="utf-8"))) if numbers.exists() else None


def _print_contents(contents: Contents) -> None:
    for table, count in contents.row_counts.items():
        print(f"  {table}: {count}")
    print(f"  sum of operations: {contents.ledger_total}")


def _describe(error: BaseException | None) -> str:
    """Without the detail, which may quote a row, and without the connection."""
    if isinstance(error, RestoreError):
        return str(error)
    cause = getattr(error, "orig", None) or error  # SQLAlchemy wraps the driver's error
    diag = getattr(cause, "diag", None)
    return (diag and diag.message_primary) or type(cause).__name__


if __name__ == "__main__":
    main()
