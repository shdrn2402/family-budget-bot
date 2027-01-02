"""The bot's Lambda entry point against a real database and a fake Telegram (#111)."""
import multiprocessing
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import boto3
import psycopg
import pytest
from moto import mock_aws
from sqlalchemy.engine import URL
from telegram.request import HTTPXRequest

from bot import parameters, webhook
from bot.config import Config
from bot.services.backup import BackupResult
from db import pool, transactions
from tests.integration.conftest import CATEGORY_RESTAURANTS, CATEGORY_SALARY, Household, connect
from tests.integration.lambda_bot import BOT, TOKEN, FakeTelegram, deliver, request

BUCKET = "test-landing"
LATE_EVENING = datetime(2026, 6, 1, 22, 30, tzinfo=timezone.utc)  # already 2 June in Israel


@pytest.fixture
def telegram(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeTelegram]:
    fake = FakeTelegram()
    monkeypatch.setattr(HTTPXRequest, "do_request", fake.do_request)
    monkeypatch.setattr(webhook, "_application", None)
    monkeypatch.setattr(webhook, "load_settings", lambda: None)
    monkeypatch.setattr(Config, "TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(Config, "ALLOWED_USER_IDS", [1001])
    monkeypatch.setattr(Config, "BOT_TIMEZONE", "Asia/Jerusalem")
    yield fake


@pytest.fixture
def conninfo(seeded_url: URL, household: Household, monkeypatch: pytest.MonkeyPatch) -> str:
    text = seeded_url.set(drivername="postgresql").render_as_string(hide_password=False)
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", text)
    return text


def _user(user_id: int = 1001) -> dict[str, Any]:
    return {"id": user_id, "is_bot": False, "first_name": "Test", "language_code": "en"}


def _message(user_id: int = 1001, **content: Any) -> dict[str, Any]:
    return {
        "message_id": 10, "date": int(LATE_EVENING.timestamp()), "chat": {"id": user_id, "type": "private"},
        "from": _user(user_id), **content,
    }


def _text(update_id: int, text: str, user_id: int = 1001, message_id: int | None = None, **content: Any) -> dict[str, Any]:
    message = _message(user_id, text=text, **content) | {"message_id": message_id or update_id}
    return {"update_id": update_id, "message": message}


def _press(update_id: int, data: str, question: dict[str, Any]) -> dict[str, Any]:
    query = {"id": "1", "from": _user(), "chat_instance": "1", "data": data, "message": question}
    return {"update_id": update_id, "callback_query": query}


def _entries(url: URL) -> list[tuple[Any, ...]]:
    with connect(url) as conn:
        return conn.execute("SELECT description, amount, date::date FROM budget.transactions ORDER BY id").fetchall()


# The tests are synchronous, as Lambda calls the handler: it runs its own event loop.

def test_an_expense_is_saved_with_the_day_it_was_sent(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    assert webhook.handler(request(_text(1, "testcoffee testcash 25, taxi testcash 40 yesterday")), None) == {
        "statusCode": 200
    }
    assert _entries(seeded_url) == [("testcoffee", -25, date(2026, 6, 2)), ("taxi", -40, date(2026, 6, 1))]
    [reply] = telegram.sent()
    assert "testcoffee: -25.00 ₪" in reply["text"]


def test_a_repeated_update_saves_and_answers_nothing(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    update = _text(1, "testcoffee testcash 25")
    for _ in range(3):
        assert webhook.handler(request(update), None)["statusCode"] == 200
    assert len(_entries(seeded_url)) == 1
    assert len(telegram.sent()) == 1

    # The same text in a new message is a new expense.
    webhook.handler(request(_text(2, "testcoffee testcash 25")), None)
    assert len(_entries(seeded_url)) == 2


def test_copies_that_arrive_at_once_save_one_expense(conninfo: str, seeded_url: URL) -> None:
    update = _text(1, "testcoffee testcash 25")
    with ProcessPoolExecutor(6, mp_context=multiprocessing.get_context("spawn")) as processes:
        runs = [processes.submit(deliver, conninfo, 1001, update) for _ in range(12)]
        assert sum(run.result() for run in runs) == 1
    assert len(_entries(seeded_url)) == 1


def test_a_failed_copy_does_not_block_the_next_one(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("failed after the claim")

    update = _text(1, "testcoffee testcash 25")
    with monkeypatch.context() as patched:
        patched.setattr("bot.handlers.expense.save_expense_item", broken)
        webhook.handler(request(update), None)
    assert _entries(seeded_url) == []
    assert telegram.sent()[-1]["text"].startswith("❌")

    webhook.handler(request(update), None)
    assert len(_entries(seeded_url)) == 1


def test_an_old_claim_does_not_swallow_a_new_update_with_the_same_number(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL
) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25")), None)
    with connect(seeded_url) as conn:
        conn.execute("UPDATE app.telegram_updates SET received_at = now() - interval '8 days'")
    webhook.handler(request(_text(1, "taxi testcash 40", message_id=2)), None)
    webhook.handler(request(_text(1, "taxi testcash 40", message_id=2)), None)
    assert [name for name, *_ in _entries(seeded_url)] == ["testcoffee", "taxi"]


# --- What was typed and changed is kept as it was (#115) --------------------------------

def _typed(url: URL) -> list[tuple[Any, ...]]:
    with connect(url) as conn:
        return conn.execute("SELECT * FROM raw.raw_bot ORDER BY user_id, message_id, item_no").fetchall()


def _actions(url: URL) -> list[tuple[Any, ...]]:
    with connect(url) as conn:
        return conn.execute(
            "SELECT user_id, message_id, item_no, action, value FROM raw.raw_bot_actions ORDER BY id"
        ).fetchall()


def _ids(url: URL) -> list[int]:
    with connect(url) as conn:
        return [tx_id for (tx_id,) in conn.execute("SELECT id FROM budget.transactions ORDER BY id")]


def _click(update_id: int, data: str) -> None:
    menu = {"message_id": 900, "date": 1, "chat": {"id": 1001, "type": "private"}, "from": BOT, "text": "?"}
    webhook.handler(request(_press(update_id, data, menu)), None)


def _answer(update_id: int, question: str, text: str) -> None:
    asked = {"message_id": 900, "date": 1, "chat": {"id": 1001, "type": "private"}, "from": BOT, "text": question}
    webhook.handler(request(_text(update_id, text, reply_to_message=asked)), None)


def test_every_entry_is_kept_as_typed_and_the_ledger_leads_to_it(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, household: Household
) -> None:
    text = "TestCoffee TestCash 12,50 with Anna nis,\n taxi testtransit 400 yesterday"
    webhook.handler(request(_text(1, text, message_id=77)), None)

    cash, transit = household.cash_account, household.transit_account
    rows = _typed(seeded_url)
    assert [row[:-1] for row in rows] == [
        (1001, 77, 1, text, date(2026, 6, 2), "testcoffee", Decimal("12.5"), "TestCash", cash, "with Anna", LATE_EVENING),
        (1001, 77, 2, text, date(2026, 6, 1), "taxi", 400, "testtransit", transit, None, LATE_EVENING),
    ]
    assert all(row[-1] is not None for row in rows)
    with connect(seeded_url) as conn:
        assert conn.execute(
            "SELECT user_id, message_id, item_no, description, amount FROM budget.transactions ORDER BY id"
        ).fetchall() == [(1001, 77, 1, "testcoffee", Decimal("-12.5")), (1001, 77, 2, "taxi", -400)]


def test_a_repeated_update_is_kept_once(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    for _ in range(3):
        webhook.handler(request(_text(1, "testcoffee testcash 25, taxi testcash 40")), None)
    assert len(_typed(seeded_url)) == len(_entries(seeded_url)) == 2


def test_a_wrong_entry_leaves_both_tables_empty(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25, taxi 40")), None)
    assert _typed(seeded_url) == _entries(seeded_url) == []
    assert telegram.sent()[-1]["text"].startswith("Nothing was saved.\n❌ Entry 2 “taxi 40”")


@pytest.mark.parametrize("failing_call", [1, 2])
def test_a_failed_write_leaves_nothing_in_either_table(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, monkeypatch: pytest.MonkeyPatch, failing_call: int
) -> None:
    calls: list[int] = []
    insert = transactions.insert_manual

    async def broken(*args: Any, **kwargs: Any) -> int:
        calls.append(1)
        if len(calls) == failing_call:
            raise RuntimeError("failed after the typed entry was written")
        return await insert(*args, **kwargs)

    update = _text(1, "testcoffee testcash 25, taxi testcash 40")
    with monkeypatch.context() as patched:
        patched.setattr("db.transactions.insert_manual", broken)
        webhook.handler(request(update), None)
    assert len(calls) == failing_call
    assert _typed(seeded_url) == _entries(seeded_url) == []

    webhook.handler(request(update), None)
    assert len(_typed(seeded_url)) == len(_entries(seeded_url)) == 2


def test_every_edit_is_kept_in_its_order(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25, taxi testcash 40", message_id=77)), None)
    typed = _typed(seeded_url)
    coffee, taxi = _ids(seeded_url)

    _click(2, f"cat_one:{taxi}:{CATEGORY_RESTAURANTS}:{coffee},{taxi}:")
    _answer(3, f"Please write the new name as a reply to this message.\n[ID: {taxi}]", " Night Taxi ")
    _answer(4, f"Please write the new amount as a reply to this message.\n[ID_SUM: {taxi}]", " 41,50 ")
    _click(5, f"cat_shop:{coffee}:{CATEGORY_SALARY}:{coffee},{taxi}:")
    _click(6, f"delete_tx:{taxi}:{coffee},{taxi}:")

    assert _actions(seeded_url) == [
        (1001, 77, 2, "set_category", str(CATEGORY_RESTAURANTS)),
        (1001, 77, 2, "set_name", "night taxi"),
        (1001, 77, 2, "set_amount", "41,50"),
        (1001, 77, 1, "set_category_shop", str(CATEGORY_SALARY)),
        (1001, 77, 2, "delete", None),
    ]
    assert _entries(seeded_url) == [("testcoffee", 25, date(2026, 6, 2))]  # income now
    assert _typed(seeded_url) == typed


@pytest.mark.parametrize("typed", ["70,50", "-70,50"])
def test_a_new_amount_keeps_the_sign_of_the_row(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, typed: str
) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25, taxi testcash 40", message_id=77)), None)
    income, expense = _ids(seeded_url)
    _click(2, f"cat_one:{income}:{CATEGORY_SALARY}:{income},{expense}:")
    assert [amount for _, amount, _ in _entries(seeded_url)] == [25, -40]

    for update_id, tx_id in ((3, income), (4, expense)):
        _answer(update_id, f"Please write the new amount as a reply to this message.\n[ID_SUM: {tx_id}]", typed)

    assert [amount for _, amount, _ in _entries(seeded_url)] == [Decimal("70.5"), Decimal("-70.5")]
    assert _actions(seeded_url)[1:] == [(1001, 77, 1, "set_amount", typed), (1001, 77, 2, "set_amount", typed)]


def test_an_amount_that_cannot_be_read_is_not_an_edit(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25")), None)
    _answer(2, f"Please write the new amount as a reply to this message.\n[ID_SUM: {_ids(seeded_url)[0]}]", "a lot")
    assert _actions(seeded_url) == []
    assert _entries(seeded_url)[0][1] == -25


def test_edits_of_rows_that_were_not_typed_or_are_gone_are_not_kept(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL
) -> None:
    """Older operations and statement purchases have no typed entry. They are edited as before."""
    with connect(seeded_url) as conn:
        conn.execute(
            "INSERT INTO budget.transactions (user_id, amount, description, date) "
            "VALUES (1001, -1, 'old', now()), (1001, -2, 'other', now())"
        )
    old, other = _ids(seeded_url)
    gone = other + 1000

    for tx_id, first_update in ((old, 10), (gone, 20)):
        _click(first_update, f"cat_one:{tx_id}:{CATEGORY_RESTAURANTS}:{tx_id}:")
        _click(first_update + 1, f"cat_shop:{tx_id}:{CATEGORY_RESTAURANTS}:{tx_id}:")
        _answer(first_update + 2, f"Please write the new name as a reply to this message.\n[ID: {tx_id}]", "new")
        _answer(first_update + 3, f"Please write the new amount as a reply to this message.\n[ID_SUM: {tx_id}]", "7")
    assert [row[:2] for row in _entries(seeded_url)] == [("new", -7), ("other", -2)]
    for number, tx_id in enumerate((old, gone)):
        _click(30 + number, f"delete_tx:{tx_id}:{tx_id}:")

    assert [row[:2] for row in _entries(seeded_url)] == [("other", -2)]
    assert _actions(seeded_url) == []
    assert not any("❌" in message["text"] for message in telegram.sent())


def test_an_edit_that_cannot_be_kept_is_not_made(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("failed after the change in the ledger")

    webhook.handler(request(_text(1, "testcoffee testcash 25")), None)
    [tx_id] = _ids(seeded_url)
    before = _entries(seeded_url)
    monkeypatch.setattr("db.raw_bot.add_action", broken)

    _click(2, f"cat_one:{tx_id}:{CATEGORY_SALARY}:{tx_id}:")
    _click(3, f"cat_shop:{tx_id}:{CATEGORY_SALARY}:{tx_id}:")
    _answer(4, f"Please write the new name as a reply to this message.\n[ID: {tx_id}]", "new")
    _answer(5, f"Please write the new amount as a reply to this message.\n[ID_SUM: {tx_id}]", "7")
    _click(6, f"delete_tx:{tx_id}:{tx_id}:")

    assert _entries(seeded_url) == before
    assert _actions(seeded_url) == []


# --- Who may call, and the database ------------------------------------------------------

@pytest.mark.parametrize("secret", ["", "wrong", "неверный"])
def test_other_callers_are_rejected_before_anything_happens(
    telegram: FakeTelegram, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", "postgresql://nobody@localhost:1/none")
    assert webhook.handler(request(_text(1, "testcoffee testcash 25"), secret), None) == {"statusCode": 403}
    without_header = request(_text(1, "x")) | {"headers": {}}
    assert webhook.handler(without_header, None) == {"statusCode": 403}
    assert telegram.calls == []


def test_a_stranger_gets_nothing_but_a_refusal(telegram: FakeTelegram, conninfo: str, seeded_url: URL) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25", user_id=666)), None)
    assert _entries(seeded_url) == []
    assert [m["text"] for m in telegram.sent()] == ["Sorry, this bot is private."]


def test_connections_that_died_between_calls_do_not_matter(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL
) -> None:
    webhook.handler(request(_text(1, "testcoffee testcash 25")), None)
    with connect(seeded_url) as conn:
        left = conn.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
            "AND pid <> pg_backend_pid() AND application_name = '' AND query LIKE '%telegram_updates%'"
        ).fetchone()
        assert left == (0,)  # nothing stays open, so Neon can sleep
        _drop_connections(conn)
    webhook.handler(request(_text(2, "taxi testcash 40")), None)
    assert len(_entries(seeded_url)) == 2


async def test_polling_replaces_a_dead_connection(conninfo: str, seeded_url: URL) -> None:
    await pool.open_pool(conninfo, min_size=1, max_size=1)
    try:
        for _ in range(2):
            async with pool.connection() as conn:
                await conn.execute("SELECT 1 FROM transactions")
            with connect(seeded_url) as other:
                _drop_connections(other)
    finally:
        await pool.close_pool()


def _drop_connections(conn: psycopg.Connection) -> None:
    """What Neon does when it goes to sleep."""
    conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = current_database() AND pid <> pg_backend_pid()"
    )


def test_without_the_database_telegram_has_to_send_the_update_again(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    update = _text(1, "testcoffee testcash 25")
    with monkeypatch.context() as patched:
        patched.setattr(Config, "NEON_DATABASE_URL", "postgresql://someone:hidden@localhost:1/budget")
        patched.setattr(webhook, "DATABASE_TIMEOUT_SECONDS", 0.5)
        with pytest.raises(webhook.DatabaseUnavailableError) as error:
            webhook.handler(request(update), None)
    assert "hidden" not in str(error.value) + caplog.text
    assert telegram.sent() == []

    webhook.handler(request(update), None)
    assert len(_entries(seeded_url)) == 1


def test_the_connection_string_is_read_from_the_parameter_store(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", None)
    monkeypatch.setattr(Config, "NEON_URL_PARAMETER", "/test/neon/url")
    parameters.read_parameter.cache_clear()
    update = request(_text(1, "testcoffee testcash 25"))
    with mock_aws():
        with pytest.raises(webhook.DatabaseUnavailableError):  # no parameter: Telegram has to try again
            webhook.handler(update, None)
        assert telegram.sent() == []

        boto3.client("ssm").put_parameter(Name="/test/neon/url", Value=conninfo, Type="SecureString")
        webhook.handler(update, None)
    parameters.read_parameter.cache_clear()
    assert len(_entries(seeded_url)) == 1
    assert conninfo not in caplog.text


def test_a_broken_body_is_refused(telegram: FakeTelegram) -> None:
    assert webhook.handler(request({}) | {"body": "{"}, None) == {"statusCode": 400}


def test_a_statement_goes_from_the_chat_to_s3(
    telegram: FakeTelegram, conninfo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    monkeypatch.setattr(Config, "LANDING_BUCKET", BUCKET)
    telegram.file = b"statement bytes"
    file_message = _message(document={"file_id": "file_1", "file_unique_id": "u1", "file_name": "FibiSave77.xls"})
    with mock_aws():
        client = boto3.client("s3", region_name="eu-central-1")
        client.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-central-1"})

        webhook.handler(request({"update_id": 1, "message": file_message}), None)
        [question] = telegram.sent()
        assert question["reply_parameters"]["message_id"] == 10  # a reply to the file
        button = question["reply_markup"]["inline_keyboard"][-1][-1]
        assert button["callback_data"] == "stmt:leumi:2026_06"

        asked = {"message_id": 900, "date": 1, "chat": {"id": 1001, "type": "private"}, "from": BOT,
                 "text": "?", "reply_to_message": file_message}
        webhook.handler(request(_press(2, button["callback_data"], asked)), None)

        [stored] = client.list_objects_v2(Bucket=BUCKET)["Contents"]
        assert stored["Key"] == "source=leumi/FibiSave_2026_06.xls"
        saved = client.get_object(Bucket=BUCKET, Key=stored["Key"])
        assert (saved["Body"].read(), saved["Metadata"]) == (b"statement bytes", {"sender-id": "1001"})
    assert "FibiSave_2026_06.xls" in telegram.sent("editMessageText")[-1]["text"]


def test_a_repeated_backup_command_makes_one_copy(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    copies: list[int] = []
    monkeypatch.setattr("bot.handlers.admin.make_backup", lambda: copies.append(1) or BackupResult.DONE)
    command = _text(1, "/backup")
    command["message"]["entities"] = [{"type": "bot_command", "offset": 0, "length": 7}]

    for is_admin, update_id in ((False, 1), (True, 2), (True, 2)):
        with connect(seeded_url) as conn:
            conn.execute("UPDATE budget.users SET is_admin = %s WHERE id = 1001", (is_admin,))
        webhook.handler(request(command | {"update_id": update_id}), None)
        assert len(copies) == is_admin
    assert len(telegram.sent()) == 2  # the refusal and the result


def test_the_webhook_is_managed_by_a_direct_call(telegram: FakeTelegram) -> None:
    url = "https://example.lambda-url.eu-central-1.on.aws/"
    assert webhook.handler({"task": "set_webhook", "url": url}, None)["url"] == url
    [call] = telegram.sent("setWebhook")
    assert call["secret_token"] == webhook.webhook_secret(TOKEN)
    assert call["allowed_updates"] == ["message", "callback_query"]
    assert not call.get("drop_pending_updates")

    assert webhook.handler({"task": "webhook_info"}, None)["pending_updates"] == 3
    assert webhook.handler({"task": "delete_webhook"}, None)["url"] == ""
    with pytest.raises(ValueError):
        webhook.handler({"task": "something"}, None)


def test_income_saved_by_its_words_is_not_reported_without_a_category(
    telegram: FakeTelegram, conninfo: str, seeded_url: URL
) -> None:
    """The entry gets "Other Income" when it is saved, so the answer must not say that the category is missing."""
    webhook.handler(request(_text(1, "премия testcash 500, nosuchitem testcash 5")), None)

    with connect(seeded_url) as conn:
        assert conn.execute("SELECT amount, category_id FROM budget.transactions ORDER BY id").fetchall() == [
            (500, 13), (-5, None)
        ]
    income, unknown, *_ = telegram.sent()[0]["text"].split("\n")
    assert income.startswith("✅ премия: +500.00 ₪") and unknown.startswith("❓ nosuchitem: -5.00 ₪")
