"""The bot's data moves, is backed up and comes back, next to tables that are not the bot's (#111)."""
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import boto3
import pytest
from moto import mock_aws
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import URL

from bot.config import Config
from bot.db_migrate import downgrade_to, head_revision, run_migrations
from maintenance import BOT_SCHEMAS, BOT_TABLES, backup, migrate
from maintenance import restore as restore_module
from maintenance.contents import Contents, read_contents
from maintenance.restore import MigrationsFailedError, RestoreError, restore
from maintenance.tools import DEBIAN_FOLDER, ToolError, run_tool
from tests.integration.conftest import connect
from tests.integration.schema_snapshot import schema_snapshot

ROOT = Path(__file__).resolve().parent.parent.parent
BUCKET = "test-landing"
SUNDAY = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
MONDAY = datetime(2026, 12, 28, 1, tzinfo=timezone.utc)
COMMENT = "tab\there, line\nbreak, back\\slash, \\. and 50% ₪ \u2028 ещё"


@pytest.fixture(scope="session")
def programs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The folder with pg_dump, pg_restore and psql 18. Where they are not installed, the server's image has them."""
    if DEBIAN_FOLDER.exists():
        return DEBIAN_FOLDER
    if not shutil.which("docker"):
        if os.getenv("CI"):
            pytest.fail("CI must run these tests: it needs PostgreSQL 18's programs or docker")
        pytest.skip("needs PostgreSQL 18's programs or docker")
    folder = tmp_path_factory.mktemp("bin")
    volumes = " ".join(f'-v "{path}:{path}"' for path in (tempfile.gettempdir(), ROOT))
    for name in ("pg_dump", "pg_restore", "psql"):
        script = folder / name
        script.write_text(
            f'#!/bin/sh\nexec docker run --rm --network host --user "$(id -u):$(id -g)" -e PGPASSWORD '
            f'{volumes} postgres:18 {name} "$@"\n'
        )
        script.chmod(0o755)
    return folder


@pytest.fixture(autouse=True)
def use_programs(programs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PG_BIN", str(programs))


def _conninfo(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def _fill_raw_bot(url: URL) -> None:
    with connect(url) as conn:
        conn.execute(
            "INSERT INTO raw.raw_bot (user_id, message_id, item_no, raw_text, expense_date, item_name, amount, account, "
            "account_id, comment, sent_at) SELECT 1001, 10, n, %s, '2026-06-01', 'item ' || n, n + 0.35, 'Нал', 1, "
            "CASE WHEN n > 1 THEN 'note' END, '2026-06-01 22:30+00' FROM generate_series(1, 3) n",
            (COMMENT,),
        )
        conn.execute(
            "INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action, value) "
            "VALUES (1001, 10, 1, 'set_name', %s), (1001, 10, 1, 'delete', NULL)",
            (COMMENT,),
        )


def _fill(url: URL) -> None:
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.users (id, name) VALUES (1001, 'Test User')")
        conn.execute("INSERT INTO budget.accounts (name, type, owner_id) VALUES ('{\"en\": \"Card\"}', 'card', 1001)")
        conn.execute(
            "INSERT INTO budget.transactions (user_id, account_id, amount, description, comment, date) "
            "SELECT 1001, (SELECT max(id) FROM budget.accounts), -n - 0.35, 'item ' || n, "
            "CASE WHEN n > 1 THEN %s END, now() FROM generate_series(1, 5) n",
            (COMMENT,),
        )


@pytest.fixture
def source(create_database: Callable[[], URL]) -> URL:
    """The old server: the bot's data one migration behind."""
    url = create_database()
    run_migrations(url, max_retries=1)
    downgrade_to("0006", url)
    _fill(url)
    return url


@pytest.fixture
def neon(create_database: Callable[[], URL], monkeypatch: pytest.MonkeyPatch) -> URL:
    """The target with loaded statements in the schema raw."""
    url = create_database()
    with connect(url) as conn:
        conn.execute((ROOT / "ingestion" / "create_tables.sql").read_bytes())
        conn.execute(
            "INSERT INTO raw.raw_bit (file_name, row_number, date, status, description, amount, payment_method, direction, "
            "counterparty, parser_version) SELECT 'f', n, now(), 's', 'd', n, 'p', 'd', 'c', '1' FROM generate_series(1, 7) n"
        )
        conn.execute(
            "INSERT INTO raw.raw_leumi (file_name, row_number, date, description, parser_version) "
            "SELECT 'f', n, now(), 'd', '1' FROM generate_series(1, 4) n"
        )
        conn.execute(
            "INSERT INTO raw.raw_isracard (file_name, row_number, section, merchant, card_owner, parser_version) "
            "SELECT 'f', n, 's', 'm', 'o', '1' FROM generate_series(1, 5) n"
        )
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", _conninfo(url))
    monkeypatch.setattr(Config, "LANDING_BUCKET", BUCKET)
    return url


def _bot_data(url: URL) -> dict[str, Any]:
    with connect(url) as conn:
        schema = schema_snapshot(conn)
        # Without the column numbers: a column that was dropped before leaves a gap in the source.
        schema["columns"] = [(table, *column) for table, _, *column in schema["columns"]]
        # A check on a list of values comes back from a dump with its casts written another way.
        schema["constraints"] = [
            (*constraint, re.sub(r"::(text|character varying)|\[\]|[()]", "", definition))
            for *constraint, definition in schema["constraints"]
        ]
        return {
            "transactions": conn.execute("SELECT * FROM budget.transactions ORDER BY id").fetchall(),
            "categories": conn.execute("SELECT id, parent_id, name FROM budget.categories ORDER BY id").fetchall(),
            "accounts": conn.execute("SELECT * FROM budget.accounts ORDER BY id").fetchall(),
            "revision": conn.execute("SELECT version_num FROM alembic_version").fetchall(),
            "raw_bot": conn.execute("SELECT * FROM raw.raw_bot ORDER BY message_id, item_no").fetchall(),
            "raw_bot_actions": conn.execute("SELECT * FROM raw.raw_bot_actions ORDER BY id").fetchall(),
            "schema": schema,
        }


def _raw_state(url: URL) -> list[Any]:
    """Contents, physical place and structure: any write to the statement tables would show."""
    with connect(url) as conn:
        return [
            conn.execute("SELECT ctid::text, xmin::text, * FROM raw.raw_bit ORDER BY row_number").fetchall(),
            conn.execute(
                "SELECT oid, relname, relfilenode FROM pg_class WHERE relname ~ '^raw_(isracard|leumi|bit)' ORDER BY relname"
            ).fetchall(),
            conn.execute("SELECT ctid::text, xmin::text, * FROM raw.raw_leumi ORDER BY row_number").fetchall(),
            conn.execute("SELECT ctid::text, xmin::text, * FROM raw.raw_isracard ORDER BY row_number").fetchall(),
        ]


def _is_empty(url: URL) -> bool:
    with connect(url) as conn:
        return conn.execute(
            "SELECT NOT EXISTS (SELECT FROM pg_namespace WHERE nspname IN ('app', 'budget')) "
            "AND to_regclass('public.alembic_version') IS NULL AND to_regclass('raw.raw_bot') IS NULL"
        ).fetchone()[0]


def _archive(url: URL, folder: Path) -> tuple[Path, Contents]:
    file = folder / f"{url.database}.dump"
    return file, backup.create_archive(_conninfo(url), file)


def _old_copy(url: URL, folder: Path) -> Path:
    """As the nightly copies were made before: two scripts of pg_dump, one after the other."""
    parts = (["--schema=app", "--schema=budget"], [f"--table={name}" for name in BOT_TABLES])
    text = "".join(run_tool("pg_dump", "--no-owner", "--no-privileges", *part, conninfo=_conninfo(url)) for part in parts)
    file = folder / f"{url.database}.sql.gz"
    file.write_bytes(gzip.compress(text.encode()))
    return file


# --- Restoring -------------------------------------------------------------------------

@pytest.mark.parametrize("old_format", [False, True])
def test_the_bots_data_is_loaded_next_to_the_statements(
    source: URL, neon: URL, tmp_path: Path, old_format: bool
) -> None:
    raw = _raw_state(neon)
    file, contents = (_old_copy(source, tmp_path), None) if old_format else _archive(source, tmp_path)

    restored = restore(_conninfo(neon), file, contents)

    assert restored.row_counts["budget.transactions"] == 5
    assert str(restored.ledger_total) == "-16.75"
    run_migrations(source, max_retries=1)  # the target is at the latest revision already
    assert _bot_data(neon) == _bot_data(source)
    assert _bot_data(neon)["revision"] == [(head_revision(),)]
    assert _bot_data(neon)["raw_bot"] == []
    assert _raw_state(neon) == raw
    with connect(neon) as conn:  # new rows continue after the loaded ones
        new_id = conn.execute(
            "INSERT INTO budget.transactions (user_id, amount, description, date) VALUES (1001, -1, 'x', now()) RETURNING id"
        ).fetchone()[0]
        assert new_id > max(row[0] for row in _bot_data(source)["transactions"])


@pytest.mark.parametrize("old_format", [False, True])
def test_existing_data_is_replaced_only_when_asked(source: URL, neon: URL, tmp_path: Path, old_format: bool) -> None:
    raw = _raw_state(neon)
    file, contents = (_old_copy(source, tmp_path), None) if old_format else _archive(source, tmp_path)
    restore(_conninfo(neon), file, contents)
    with connect(neon) as conn:
        conn.execute("UPDATE budget.transactions SET description = 'written later'")
    _fill_raw_bot(neon)
    before = _bot_data(neon)

    with pytest.raises(RestoreError, match="already has"):
        restore(_conninfo(neon), file, contents)
    assert _bot_data(neon) == before

    restore(_conninfo(neon), file, contents, replace=True)
    assert _bot_data(neon)["transactions"][0][5] != "written later"
    assert _bot_data(neon)["raw_bot"] == []  # the copy is older than these tables
    assert _raw_state(neon) == raw


@pytest.mark.parametrize("failure", ["count", "missing table", "total", "error"])
@pytest.mark.parametrize("replace", [False, True])
def test_a_mismatch_or_an_error_leaves_everything_as_it_was(
    source: URL, neon: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, replace: bool
) -> None:
    file, contents = _archive(source, tmp_path)
    if replace:
        restore(_conninfo(neon), file, contents)
        _fill_raw_bot(neon)
    before, raw = _bot_data(neon) if replace else None, _raw_state(neon)
    counts, total = contents.row_counts, contents.ledger_total
    message = "row counts do not match"
    if failure == "count":
        contents = Contents(counts | {"budget.transactions": 4}, total)
    elif failure == "missing table":
        contents = Contents(counts | {"budget.other": 0}, total)
    elif failure == "total":
        contents, message = Contents(counts, total + Decimal("0.01")), "sum of the operations does not match"
    else:
        monkeypatch.setattr(restore_module, "_check_sql", lambda _: "SELECT 1 / 0;")
        message = "division by zero"
    with pytest.raises(ToolError, match=message):
        restore(_conninfo(neon), file, contents, replace=replace)
    if replace:
        assert _bot_data(neon) == before
    else:
        assert _is_empty(neon)
    assert _raw_state(neon) == raw


def test_failed_migrations_keep_the_loaded_data(
    source: URL, neon: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(restore_module, "migrate", lambda *_, **__: 1 / 0)
    with pytest.raises(MigrationsFailedError):
        restore(_conninfo(neon), *_archive(source, tmp_path))
    with connect(neon) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == ("0006",)
        assert conn.execute("SELECT count(*) FROM budget.transactions").fetchone() == (5,)


def test_a_view_that_would_vanish_stops_the_replacement(source: URL, neon: URL, tmp_path: Path) -> None:
    file, contents = _archive(source, tmp_path)
    restore(_conninfo(neon), file, contents)
    with connect(neon) as conn:
        conn.execute("CREATE VIEW public.report AS SELECT sum(amount) FROM budget.transactions")
    with pytest.raises(ToolError, match="not the bot's"):
        restore(_conninfo(neon), file, contents, replace=True)
    with connect(neon) as conn:
        assert conn.execute("SELECT * FROM public.report").fetchone() is not None


def test_a_view_on_the_typed_entries_stops_the_replacement(source: URL, neon: URL, tmp_path: Path) -> None:
    file, contents = _archive(source, tmp_path)
    restore(_conninfo(neon), file, contents)
    _fill_raw_bot(neon)
    before = _bot_data(neon)
    with connect(neon) as conn:
        conn.execute("CREATE VIEW public.report AS SELECT count(*) FROM raw.raw_bot")
    with pytest.raises(ToolError, match="other objects depend on"):
        restore(_conninfo(neon), file, contents, replace=True)
    assert _bot_data(neon) == before


@pytest.mark.parametrize("statement", [
    "INSERT INTO raw.raw_leumi (file_name, row_number, date, description, parser_version) VALUES ('f', 9, now(), 'd', '1');",
    "UPDATE raw.raw_bit SET amount = 0;",
    "DELETE FROM raw.raw_isracard;",
])
def test_a_script_that_writes_to_the_statements_is_undone(
    source: URL, neon: URL, tmp_path: Path, statement: str
) -> None:
    raw = _raw_state(neon)
    script = gzip.decompress(_old_copy(source, tmp_path).read_bytes()).decode()
    file = tmp_path / "other.sql"
    end = "-- PostgreSQL database dump complete"
    file.write_text(script[:script.rindex(end)] + f"{statement}\n{end}\n", encoding="utf-8")
    with pytest.raises(ToolError, match="Rows that are not the bot's"):
        restore(_conninfo(neon), file, None)
    assert _is_empty(neon)
    assert _raw_state(neon) == raw


def test_typed_entries_alone_are_also_existing_data(source: URL, neon: URL, tmp_path: Path) -> None:
    file, contents = _archive(source, tmp_path)
    restore(_conninfo(neon), file, contents)
    with connect(neon) as conn:
        conn.execute("DROP SCHEMA app, budget CASCADE; DROP TABLE public.alembic_version")
    with pytest.raises(RestoreError, match="already has"):
        restore(_conninfo(neon), file, contents)


def test_a_file_with_other_tables_or_an_incomplete_one_is_refused(source: URL, neon: URL, tmp_path: Path) -> None:
    good, contents = _archive(source, tmp_path)
    old = _old_copy(source, tmp_path)
    bad = tmp_path / "bad"
    text = gzip.decompress(old.read_bytes())
    for data in (
        good.read_bytes()[:-2000], old.read_bytes()[:-2000], text[:text.index(b"item 3")],
        text[:text.index(b"CREATE TABLE public.alembic_version")],  # the first of the two scripts is complete
    ):
        bad.write_bytes(data)
        with pytest.raises((RestoreError, ToolError)):
            restore(_conninfo(neon), bad, None)
        assert _is_empty(neon)

    run_tool("pg_dump", "--format=custom", f"--file={bad}", conninfo=_conninfo(neon))  # the statements
    with pytest.raises(backup.BackupError, match="more than the bot's data"):
        restore(_conninfo(neon), bad, contents)
    assert _is_empty(neon)


def test_an_old_copy_without_operations_is_refused(source: URL, neon: URL, tmp_path: Path) -> None:
    with connect(source) as conn:
        conn.execute("DELETE FROM budget.transactions")
    with pytest.raises(ToolError, match="no operations"):
        restore(_conninfo(neon), _old_copy(source, tmp_path), None)
    assert _is_empty(neon)


def test_no_password_in_the_arguments_and_no_rows_in_an_error(
    source: URL, neon: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[list[str]] = []
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda command, **options: commands.append(command) or run(command, **options))
    restore(_conninfo(neon), *_archive(source, tmp_path))
    assert {Path(command[0]).name for command in commands} == {"pg_dump", "pg_restore", "psql"}
    assert not any("password=" in part for command in commands for part in command)

    wrong = make_conninfo(_conninfo(neon), password="hidden-word", dbname="no_such_database")
    with pytest.raises(ToolError) as error:
        run_tool("psql", "--command=SELECT 1", conninfo=wrong)
    assert "hidden-word" not in str(error.value) and "no_such_database" not in str(error.value)

    text = gzip.decompress(_old_copy(source, tmp_path).read_bytes()).decode()
    file = tmp_path / "broken.sql"
    file.write_text(re.sub(r"(?m)^(COPY budget\.users .*\n)", r"\g<1>1002\tsecret row\n", text), encoding="utf-8")
    with pytest.raises(ToolError) as error:
        restore(_conninfo(neon), file, None, replace=True)
    assert "secret row" not in str(error.value)


# --- The script ------------------------------------------------------------------------

def _run_script(neon: URL, answer: str, *options: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/restore_db.py", *options], input=answer, capture_output=True, text=True, cwd=ROOT,
        env=os.environ | {"NEON_DATABASE_URL": _conninfo(neon), "NEON_URL_PARAMETER": ""},
    )


def test_the_script_needs_the_host_twice_and_saves_the_current_data(
    source: URL, neon: URL, tmp_path: Path, create_database: Callable[[], URL]
) -> None:
    file, contents = _archive(source, tmp_path)
    file.with_name(f"{file.name}.json").write_text(json.dumps(contents.to_metadata()))
    options = ["--file", str(file), "--host", neon.host]

    assert "--host" in _run_script(neon, f"{neon.host}\n", "--file", str(file)).stderr
    for wrong in (neon.database, "ep-another-host", ""):
        assert "Aborted" in _run_script(neon, f"{wrong}\n", *options).stderr
    assert _is_empty(neon)
    result = _run_script(neon, f"{neon.host}\n", *options)
    assert result.returncode == 0, result.stderr
    assert "budget.transactions: 5" in result.stdout and "everything matches" in result.stdout
    result = _run_script(neon, f"{neon.host}\n", *options)
    assert result.returncode == 1 and "--replace" in result.stderr

    _fill_raw_bot(neon)
    before = _bot_data(neon)
    result = _run_script(neon, f"{neon.host}\n", *options, "--replace")
    assert result.returncode == 0, result.stderr
    saved = Path(re.search(r"is saved in (.+)", result.stdout)[1])
    numbers = saved.with_name(f"{saved.name}.json")
    try:
        assert {path.stat().st_mode & 0o777 for path in (saved, numbers)} == {0o600}
        empty = create_database()
        result = _run_script(empty, f"{empty.host}\n", "--file", str(saved), "--host", empty.host)
        assert result.returncode == 0 and "everything matches" in result.stdout
        assert _bot_data(empty) == before
    finally:
        saved.unlink()
        numbers.unlink()


def test_the_script_does_not_replace_data_that_cannot_be_saved(source: URL, neon: URL, tmp_path: Path) -> None:
    file, contents = _archive(source, tmp_path)
    restore(_conninfo(neon), file, contents)
    with connect(neon) as conn:
        conn.execute("DROP TABLE budget.transactions")
    options = ["--file", str(file), "--host", neon.host, "--replace"]

    result = _run_script(neon, f"{neon.host}\n", *options)
    assert result.returncode == 1 and "--allow-unsaved" in result.stderr
    with connect(neon) as conn:
        assert conn.execute("SELECT to_regclass('budget.transactions')").fetchone() == (None,)

    result = _run_script(neon, f"{neon.host}\n", *options, "--allow-unsaved")
    assert result.returncode == 0, result.stderr
    assert "nothing to compare" in result.stdout  # no numbers next to the file
    assert len(_bot_data(neon)["transactions"]) == 5


# --- The nightly copy ------------------------------------------------------------------

@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    backup.get_client.cache_clear()
    with mock_aws():
        client = boto3.client("s3", region_name="eu-central-1")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-central-1"})
        client.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={"Status": "Enabled"})
        yield client
    backup.get_client.cache_clear()


def _read_copy(s3: Any, key: str, folder: Path) -> tuple[Path, Contents]:
    answer = s3.get_object(Bucket=BUCKET, Key=key)
    assert sum(len(name) + len(value) for name, value in answer["Metadata"].items()) < 1024  # S3 takes 2 KB
    file = folder / Path(key).name
    file.write_bytes(answer["Body"].read())
    return file, Contents.from_metadata(answer["Metadata"])


def _set_day(monkeypatch: pytest.MonkeyPatch, day: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return day

    monkeypatch.setattr(backup, "datetime", Clock)


@pytest.mark.parametrize(("day", "keys"), [
    (SUNDAY, ["backups/bot_daily.dump", "backups/bot_weekly.dump"]), (MONDAY, ["backups/bot_daily.dump"]),
])
def test_a_copy_has_only_the_bots_data_and_can_be_restored(
    s3: Any, neon: URL, source: URL, tmp_path: Path, create_database: Callable[[], URL], monkeypatch: pytest.MonkeyPatch,
    day: datetime, keys: list[str],
) -> None:
    restore(_conninfo(neon), *_archive(source, tmp_path))
    _fill_raw_bot(neon)
    _set_day(monkeypatch, day)

    assert backup.handler({}, None)["keys"] == keys
    assert [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]] == keys
    file, contents = _read_copy(s3, keys[-1], tmp_path)
    listed = run_tool("pg_restore", "--list", str(file))
    assert "raw_bot_actions" in listed
    assert not any(name in listed for name in ("raw_isracard", "raw_leumi", "raw_bit"))

    before, raw = _bot_data(neon), _raw_state(neon)
    assert (len(before["raw_bot"]), len(before["raw_bot_actions"])) == (3, 2)
    with connect(neon) as conn:
        conn.execute("DELETE FROM budget.transactions")
        conn.execute("DELETE FROM raw.raw_bot_actions")
        conn.execute("DELETE FROM raw.raw_bot WHERE item_no = 2")
    restore(_conninfo(neon), file, contents, replace=True)
    assert _bot_data(neon) == before
    assert _raw_state(neon) == raw

    empty = create_database()  # the whole database is lost
    restore(_conninfo(empty), file, contents)
    assert _bot_data(empty) == before
    for url in (neon, empty):  # new actions come after the restored ones
        with connect(url) as conn:
            new_id = conn.execute(
                "INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action) "
                "VALUES (1001, 10, 2, 'delete') RETURNING id"
            ).fetchone()[0]
            assert new_id > max(row[0] for row in before["raw_bot_actions"])


def test_the_bots_schemas_have_only_what_belongs_to_tables(seeded_url: URL) -> None:
    """A copy is made table by table: a function or a type of its own would be missing in it."""
    with connect(seeded_url) as conn:
        assert conn.execute(
            "SELECT proname FROM pg_proc WHERE pronamespace::regnamespace::text = ANY(%(schemas)s) "
            "UNION ALL SELECT typname FROM pg_type WHERE typtype IN ('e', 'd', 'r') "
            "AND typnamespace::regnamespace::text = ANY(%(schemas)s)",
            {"schemas": list(BOT_SCHEMAS)},
        ).fetchall() == []


@pytest.mark.parametrize("schema_exists", [True, False])
def test_a_copy_made_between_the_new_code_and_the_migration_can_be_restored(
    s3: Any, neon: URL, source: URL, tmp_path: Path, create_database: Callable[[], URL], schema_exists: bool
) -> None:
    """The deploy updates the backup function first, then migrates."""
    restore(_conninfo(neon), *_archive(source, tmp_path))
    downgrade_to("0008", neon)
    if not schema_exists:
        with connect(neon) as conn:
            for table in ("raw_isracard", "raw_leumi", "raw_bit"):
                conn.execute(f"ALTER TABLE raw.{table} SET SCHEMA public")
            conn.execute("DROP SCHEMA raw")

    assert backup.handler({"manual": True}, None) == {"ok": True}

    file, contents = _read_copy(s3, backup.MANUAL_KEY, tmp_path)
    run_migrations(neon, max_retries=1)
    before = _bot_data(neon)
    _fill_raw_bot(neon)
    empty = create_database()
    for url in (neon, empty):
        restore(_conninfo(url), file, contents, replace=True)
        assert _bot_data(url) == before


def test_a_requested_copy_is_the_same_and_leaves_the_nightly_ones_alone(
    s3: Any, neon: URL, source: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restore(_conninfo(neon), *_archive(source, tmp_path))
    _set_day(monkeypatch, SUNDAY)

    assert backup.handler({"manual": True}, None) == {"ok": True}
    assert [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]] == ["backups/bot_manual.dump"]

    backup.handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert len(s3.list_object_versions(Bucket=BUCKET, Prefix=backup.MANUAL_KEY)["Versions"]) == 1
    manual, nightly = (
        _read_copy(s3, key, tmp_path)[1] for key in (backup.MANUAL_KEY, backup.DAILY_KEY)
    )
    assert manual == nightly
    with connect(neon) as conn:
        assert manual == read_contents(conn)


def test_the_script_reads_a_copy_with_its_numbers_from_s3(
    s3: Any, neon: URL, source: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import restore_db

    restore(_conninfo(neon), *_archive(source, tmp_path))
    backup.handler({}, None)
    first = s3.list_object_versions(Bucket=BUCKET, Prefix=backup.DAILY_KEY)["Versions"][0]["VersionId"]
    with connect(neon) as conn:
        conn.execute("DELETE FROM budget.transactions WHERE id = (SELECT max(id) FROM budget.transactions)")
    backup.handler({}, None)
    file = tmp_path / "copy"
    for version, count in ((None, 4), (first, 5)):
        contents = restore_db._download(backup.DAILY_KEY, version, None, file)
        assert contents.row_counts["budget.transactions"] == count
        backup.check_archive(file)

    profiles = tmp_path / "credentials"  # the keys in the environment are not used then
    profiles.write_text("[reader]\naws_access_key_id = reader-key\naws_secret_access_key = x\n")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(profiles))
    used = []
    session = boto3.Session
    monkeypatch.setattr(boto3, "Session", lambda **options: used.append(session(**options)) or used[-1])
    restore_db._download(backup.DAILY_KEY, None, "reader", file)
    assert used[0].get_credentials().access_key == "reader-key"


def test_a_failed_requested_copy_is_an_answer_and_not_an_error(s3: Any, neon: URL) -> None:
    """The alarm about the nightly copy counts the function's errors."""
    assert backup.handler({"manual": True}, None) == {"ok": False}  # the bot's data is not there
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


def test_an_empty_ledger_does_not_push_out_a_good_copy(s3: Any, neon: URL, source: URL, tmp_path: Path) -> None:
    restore(_conninfo(neon), *_archive(source, tmp_path))
    with connect(neon) as conn:
        conn.execute("DELETE FROM budget.transactions")
    with pytest.raises(backup.BackupError, match="no rows"):
        backup.handler({}, None)
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


def test_a_broken_archive_does_not_push_out_a_good_copy(
    s3: Any, neon: URL, source: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restore(_conninfo(neon), *_archive(source, tmp_path))
    backup.handler({}, None)
    good = s3.get_object(Bucket=BUCKET, Key=backup.DAILY_KEY)["Body"].read()

    def cut_off(name: str, *arguments: str, conninfo: str | None = None) -> str:
        output = run_tool(name, *arguments, conninfo=conninfo)
        if name == "pg_dump":
            file = Path(next(a for a in arguments if a.startswith("--file=")).removeprefix("--file="))
            file.write_bytes(file.read_bytes()[:-500])
        return output

    monkeypatch.setattr(backup, "run_tool", cut_off)
    with pytest.raises(backup.BackupError, match="pg_restore failed"):
        backup.handler({}, None)
    assert s3.get_object(Bucket=BUCKET, Key=backup.DAILY_KEY)["Body"].read() == good


def test_a_failed_copy_is_an_error_without_connection_details(
    s3: Any, neon: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(backup.BackupError) as error:  # the bot's data is not there
        backup.handler({}, None)
    assert neon.database not in str(error.value)

    monkeypatch.setattr(Config, "NEON_DATABASE_URL", "postgresql://someone:hidden@localhost:1/budget")
    with pytest.raises(backup.BackupError) as error:
        backup.handler({}, None)
    assert str(error.value) == "OperationalError"
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


# --- Migrations as a deploy step ---------------------------------------------------------

def test_the_deploy_creates_nothing_before_the_move_and_migrates_after_it(neon: URL, source: URL, tmp_path: Path) -> None:
    assert migrate.handler({}, None) == {"migrated": False}
    assert _is_empty(neon)

    restore(_conninfo(neon), *_archive(source, tmp_path))
    downgrade_to("0007", neon)
    assert migrate.handler({}, None) == {"migrated": True}
    with connect(neon) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (head_revision(),)


def test_a_failed_migration_names_no_connection_details(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", "postgresql://someone:hidden@localhost:1/budget")
    monkeypatch.setattr("bot.db_migrate.time.sleep", lambda _: None)
    with pytest.raises(migrate.MigrationError) as error:
        migrate.handler({}, None)
    assert str(error.value) == "OperationalError"
    assert "hidden" not in caplog.text and "someone" not in caplog.text
