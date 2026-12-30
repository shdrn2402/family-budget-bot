"""The bot's data moves, is backed up and comes back, next to tables that are not the bot's (#111)."""
import gzip
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import boto3
import psycopg
import pytest
from moto import mock_aws
from sqlalchemy.engine import URL

from bot.config import Config
from bot.db_migrate import downgrade_to, head_revision, run_migrations
from maintenance import backup, dump, migrate
from maintenance.restore import RestoreError, restore
from tests.integration.conftest import connect
from tests.integration.schema_snapshot import schema_snapshot

ROOT = Path(__file__).resolve().parent.parent.parent
BUCKET = "test-landing"
SUNDAY = datetime(2026, 12, 27, 1, tzinfo=timezone.utc)
MONDAY = datetime(2026, 12, 28, 1, tzinfo=timezone.utc)
COMMENT = "tab\there, line\nbreak, back\\slash, \\. and 50% ₪ \u2028 ещё"


@pytest.fixture(scope="session")
def pg_dump(tmp_path_factory: pytest.TempPathFactory) -> str:
    """pg_dump refuses a newer server. Where the installed one is older than 18, the server's image has the right one."""
    installed = shutil.which("pg_dump")
    if installed:
        version = subprocess.run([installed, "--version"], capture_output=True, text=True, check=True).stdout
        if int(version.split()[2].split(".")[0]) >= 18:
            return installed
    if not shutil.which("docker"):
        pytest.skip("needs pg_dump 18 or docker")
    script = tmp_path_factory.mktemp("bin") / "pg_dump"
    script.write_text('#!/bin/sh\nexec docker run --rm --network host -e PGPASSWORD postgres:18 pg_dump "$@"\n')
    script.chmod(0o755)
    return str(script)


@pytest.fixture(autouse=True)
def use_pg_dump(pg_dump: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PG_DUMP", pg_dump)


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


def _server_dump(url: URL) -> str:
    """As the old server makes it: the whole database, with owners and rights."""
    result = subprocess.run(
        [os.environ["PG_DUMP"], f"--dbname={_conninfo(url)}"], capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


# --- The move --------------------------------------------------------------------------

def test_the_bots_data_moves_next_to_the_statements(source: URL, neon: URL) -> None:
    raw = _raw_state(neon)
    text = _server_dump(source).replace(" OWNER TO postgres;", " OWNER TO role_of_the_old_server;")
    assert "role_of_the_old_server" in text

    report = restore(_conninfo(neon), dump.parse(text))

    assert report.row_counts["budget.transactions"] == 5
    assert str(report.ledger_total) == "-16.75"
    run_migrations(source, max_retries=1)  # the target is at the latest revision already
    assert _bot_data(neon) == _bot_data(source)
    assert _bot_data(neon)["revision"] == [(head_revision(),)]
    assert _bot_data(neon)["raw_bot"] == []
    assert _raw_state(neon) == raw
    with connect(neon) as conn:  # new rows continue after the moved ones
        new_id = conn.execute(
            "INSERT INTO budget.transactions (user_id, amount, description, date) VALUES (1001, -1, 'x', now()) RETURNING id"
        ).fetchone()[0]
        assert new_id > max(row[0] for row in _bot_data(source)["transactions"])


def test_existing_data_is_replaced_only_when_asked(source: URL, neon: URL) -> None:
    raw = _raw_state(neon)
    script = dump.parse(_server_dump(source))
    restore(_conninfo(neon), script)
    with connect(neon) as conn:
        conn.execute("UPDATE budget.transactions SET description = 'written later'")
    _fill_raw_bot(neon)
    before = _bot_data(neon)

    with pytest.raises(RestoreError, match="already has"):
        restore(_conninfo(neon), script)
    assert _bot_data(neon) == before

    restore(_conninfo(neon), script, replace=True)
    assert _bot_data(neon)["transactions"][0][5] != "written later"
    assert _bot_data(neon)["raw_bot"] == []  # the file is older than these tables
    assert _raw_state(neon) == raw


@pytest.mark.parametrize("failure", ["count", "total", "migration"])
def test_a_mismatch_or_an_error_leaves_nothing_behind(
    source: URL, neon: URL, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    raw = _raw_state(neon)
    script = dump.parse(_server_dump(source))
    if failure == "count":
        monkeypatch.setattr("maintenance.restore._row_counts", lambda conn: {"budget.transactions": 4})
    elif failure == "total":
        monkeypatch.setattr("maintenance.restore._ledger_total", lambda conn: 0)
    else:
        monkeypatch.setattr("maintenance.restore.migrate", lambda *_, **__: 1 / 0)
    with pytest.raises((RestoreError, ZeroDivisionError)):
        restore(_conninfo(neon), script)
    assert _is_empty(neon)
    assert _raw_state(neon) == raw


def test_a_view_that_would_vanish_stops_the_replacement(source: URL, neon: URL) -> None:
    script = dump.parse(_server_dump(source))
    restore(_conninfo(neon), script)
    with connect(neon) as conn:
        conn.execute("CREATE VIEW public.report AS SELECT sum(amount) FROM budget.transactions")
    with pytest.raises(RestoreError, match="not the bot's"):
        restore(_conninfo(neon), script, replace=True)
    with connect(neon) as conn:
        assert conn.execute("SELECT * FROM public.report").fetchone() is not None


def test_a_view_on_the_typed_entries_stops_the_replacement(source: URL, neon: URL) -> None:
    script = dump.parse(_server_dump(source))
    restore(_conninfo(neon), script)
    _fill_raw_bot(neon)
    before = _bot_data(neon)
    with connect(neon) as conn:
        conn.execute("CREATE VIEW public.report AS SELECT count(*) FROM raw.raw_bot")
    with pytest.raises(psycopg.errors.DependentObjectsStillExist):
        restore(_conninfo(neon), script, replace=True)
    assert _bot_data(neon) == before


def test_typed_entries_alone_are_also_existing_data(source: URL, neon: URL) -> None:
    script = dump.parse(_server_dump(source))
    restore(_conninfo(neon), script)
    with connect(neon) as conn:
        conn.execute("DROP SCHEMA app, budget CASCADE; DROP TABLE public.alembic_version")
    with pytest.raises(RestoreError, match="already has"):
        restore(_conninfo(neon), script)


def test_a_dump_with_other_tables_or_an_incomplete_one_is_refused(source: URL, neon: URL) -> None:
    with connect(source) as conn:
        conn.execute("CREATE TABLE public.raw_bit (id int)")
    with pytest.raises(dump.DumpError, match="more than the bot's data"):
        dump.parse(_server_dump(source))
    with connect(source) as conn:
        conn.execute("ALTER TABLE public.raw_bit SET SCHEMA raw")
    with pytest.raises(dump.DumpError, match="more than the bot's data"):
        dump.parse(_server_dump(source))
    with connect(source) as conn:
        conn.execute("DROP TABLE raw.raw_bit")
    text = _server_dump(source)
    for cut in (text.index("item 3"), text.index("ADD CONSTRAINT")):
        with pytest.raises(dump.DumpError, match="cut off|not complete"):
            dump.parse(text[:cut])
    with connect(source) as conn:
        conn.execute("DELETE FROM budget.transactions")
    with pytest.raises(dump.DumpError, match="no rows"):
        dump.parse(_server_dump(source))


def test_the_script_asks_first(source: URL, neon: URL, tmp_path: Path) -> None:
    file = tmp_path / "old.sql"
    file.write_text(_server_dump(source), encoding="utf-8")

    def run(answer: str, *options: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["python", "scripts/restore_db.py", str(file), *options], input=answer, capture_output=True, text=True,
            cwd=ROOT, env=os.environ | {"NEON_DATABASE_URL": _conninfo(neon)},
        )

    assert "Aborted" in run("something\n").stderr
    assert _is_empty(neon)
    result = run(f"{neon.database}\n")
    assert result.returncode == 0, result.stderr
    assert "budget.transactions: 5" in result.stdout
    result = run(f"{neon.database}\n")
    assert result.returncode == 1 and "--replace" in result.stderr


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


def _set_day(monkeypatch: pytest.MonkeyPatch, day: datetime) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return day

    monkeypatch.setattr(backup, "datetime", Clock)


@pytest.mark.parametrize(("day", "keys"), [
    (SUNDAY, ["backups/bot_daily.sql.gz", "backups/bot_weekly.sql.gz"]), (MONDAY, ["backups/bot_daily.sql.gz"]),
])
def test_a_copy_has_only_the_bots_data_and_can_be_restored(
    s3: Any, neon: URL, source: URL, create_database: Callable[[], URL], monkeypatch: pytest.MonkeyPatch,
    day: datetime, keys: list[str],
) -> None:
    restore(_conninfo(neon), dump.parse(_server_dump(source)))
    _fill_raw_bot(neon)
    _set_day(monkeypatch, day)

    assert backup.handler({}, None)["keys"] == keys
    assert [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]] == keys
    text = gzip.decompress(s3.get_object(Bucket=BUCKET, Key=keys[-1])["Body"].read()).decode()
    assert not any(name in text for name in ("raw_isracard", "raw_leumi", "raw_bit"))

    before, raw = _bot_data(neon), _raw_state(neon)
    assert (len(before["raw_bot"]), len(before["raw_bot_actions"])) == (3, 2)
    with connect(neon) as conn:
        conn.execute("DELETE FROM budget.transactions")
        conn.execute("DELETE FROM raw.raw_bot_actions")
        conn.execute("DELETE FROM raw.raw_bot WHERE item_no = 2")
    restore(_conninfo(neon), dump.parse(text), replace=True)
    assert _bot_data(neon) == before
    assert _raw_state(neon) == raw

    empty = create_database()  # the whole database is lost
    restore(_conninfo(empty), dump.parse(text))
    assert _bot_data(empty) == before
    for url in (neon, empty):  # new actions come after the restored ones
        with connect(url) as conn:
            new_id = conn.execute(
                "INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action) "
                "VALUES (1001, 10, 2, 'delete') RETURNING id"
            ).fetchone()[0]
            assert new_id > max(row[0] for row in before["raw_bot_actions"])


@pytest.mark.parametrize("schema_exists", [True, False])
def test_a_copy_made_between_the_new_code_and_the_migration_can_be_restored(
    s3: Any, neon: URL, source: URL, create_database: Callable[[], URL], schema_exists: bool
) -> None:
    """The deploy updates the backup function first, then migrates."""
    restore(_conninfo(neon), dump.parse(_server_dump(source)))
    downgrade_to("0008", neon)
    if not schema_exists:
        with connect(neon) as conn:
            for table in ("raw_isracard", "raw_leumi", "raw_bit"):
                conn.execute(f"ALTER TABLE raw.{table} SET SCHEMA public")
            conn.execute("DROP SCHEMA raw")

    assert backup.handler({"manual": True}, None) == {"ok": True}

    text = gzip.decompress(s3.get_object(Bucket=BUCKET, Key=backup.MANUAL_KEY)["Body"].read()).decode()
    run_migrations(neon, max_retries=1)
    before = _bot_data(neon)
    _fill_raw_bot(neon)
    empty = create_database()
    for url in (neon, empty):
        restore(_conninfo(url), dump.parse(text), replace=True)
        assert _bot_data(url) == before


def test_a_requested_copy_is_the_same_and_leaves_the_nightly_ones_alone(
    s3: Any, neon: URL, source: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    restore(_conninfo(neon), dump.parse(_server_dump(source)))
    _set_day(monkeypatch, SUNDAY)

    assert backup.handler({"manual": True}, None) == {"ok": True}
    assert [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]] == ["backups/bot_manual.sql.gz"]

    backup.handler({"source": "aws.events", "detail-type": "Scheduled Event"}, None)
    assert len(s3.list_object_versions(Bucket=BUCKET, Prefix=backup.MANUAL_KEY)["Versions"]) == 1
    manual, nightly = (
        dump.parse(gzip.decompress(s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()).decode())
        for key in (backup.MANUAL_KEY, backup.DAILY_KEY)
    )
    assert (manual.row_counts, manual.ledger_total) == (nightly.row_counts, nightly.ledger_total)


def test_a_failed_requested_copy_is_an_answer_and_not_an_error(s3: Any, neon: URL) -> None:
    """The alarm about the nightly copy counts the function's errors."""
    assert backup.handler({"manual": True}, None) == {"ok": False}  # the bot's data is not there
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


def test_an_empty_ledger_does_not_push_out_a_good_copy(s3: Any, neon: URL, source: URL) -> None:
    restore(_conninfo(neon), dump.parse(_server_dump(source)))
    with connect(neon) as conn:
        conn.execute("DELETE FROM budget.transactions")
    with pytest.raises(dump.DumpError):
        backup.handler({}, None)
    assert "Contents" not in s3.list_objects_v2(Bucket=BUCKET)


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

def test_the_deploy_creates_nothing_before_the_move_and_migrates_after_it(neon: URL, source: URL) -> None:
    assert migrate.handler({}, None) == {"migrated": False}
    assert _is_empty(neon)

    restore(_conninfo(neon), dump.parse(_server_dump(source)))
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
