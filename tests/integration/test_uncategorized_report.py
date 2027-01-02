"""The message about new purchases without a category (#157), through the function's entry point.

dbt does not run here: its tables are made by hand, with the columns that the bot reads.
"""
import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import date
from typing import Any

import psycopg
import pytest
from sqlalchemy.engine import URL
from telegram.request import HTTPXRequest

from bot import webhook
from bot.config import Config
from bot.db_migrate import downgrade_to, run_migrations, upgrade_to
from bot.handlers.uncategorized import ReportError
from bot.texts import get_text
from db import uncategorized
from db.pool import CONNECTION_KWARGS
from tests.integration.conftest import CATEGORY_RESTAURANTS, Household, connect
from tests.integration.lambda_bot import TOKEN, FakeTelegram, request
from tests.integration.schema_snapshot import schema_snapshot

ADMIN, OTHER = 1001, 1002
ADMIN_NAME, OTHER_NAME = "Test Card", "Other Card"  # the cards of the household fixture
WHOLE_LIST = (get_text("uncategorized_whole_list", "ru"), "unc_page:0")
DBT_TABLES = """
    CREATE SCHEMA intermediate;
    CREATE TABLE intermediate.int_uncategorized (spending_id text, spending_date date, amount numeric, source text,
        item_name text, rule_name text, voucher text, purchase_vouchers text[], transaction_id integer,
        user_id bigint, message_id bigint, item_no integer);
    CREATE SCHEMA marts;
    CREATE TABLE marts.spending (spending_id text, spent_by text);
"""


class Telegram(FakeTelegram):
    """Refuses the messages to some chats, as for a user who blocked the bot."""

    def __init__(self) -> None:
        super().__init__()
        self.blocked: set[int] = set()

    async def do_request(self, url: str, method: str, request_data: Any = None, **rest: Any) -> tuple[int, bytes]:
        if url.endswith("/sendMessage") and request_data.parameters["chat_id"] in self.blocked:
            return 403, json.dumps({"ok": False, "error_code": 403, "description": "Forbidden: blocked"}).encode()
        return await super().do_request(url, method, request_data, **rest)


@pytest.fixture
def telegram(seeded_url: URL, household: Household, monkeypatch: pytest.MonkeyPatch) -> Iterator[Telegram]:
    fake = Telegram()
    monkeypatch.setattr(HTTPXRequest, "do_request", fake.do_request)
    monkeypatch.setattr(webhook, "_application", None)
    monkeypatch.setattr(webhook, "load_settings", lambda: None)
    monkeypatch.setattr(Config, "TELEGRAM_TOKEN", TOKEN)
    monkeypatch.setattr(Config, "ALLOWED_USER_IDS", [ADMIN, OTHER])
    conninfo = seeded_url.set(drivername="postgresql").render_as_string(hide_password=False)
    monkeypatch.setattr(Config, "NEON_DATABASE_URL", conninfo)
    yield fake


@pytest.fixture
def dbt_tables(telegram: Telegram, seeded_url: URL) -> None:
    _execute(seeded_url, DBT_TABLES)


def _execute(url: URL, query: str, parameters: tuple[Any, ...] | None = None) -> None:
    with connect(url) as conn:
        conn.execute(query, parameters)


def _listed(url: URL, spending_id: str, name: str, spent_by: str | None = ADMIN_NAME, **columns: Any) -> None:
    """A row of both dbt tables. A card purchase gets its own voucher as the only one."""
    row: dict[str, Any] = {
        "spending_id": spending_id, "spending_date": date(2026, 6, 1), "amount": -10,
        "source": spending_id.split("/")[0], "item_name": name, "rule_name": name.upper(),
    } | columns
    if "voucher" in row:
        row.setdefault("purchase_vouchers", [row["voucher"]])
    _execute(
        url,
        f"INSERT INTO intermediate.int_uncategorized ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
        tuple(row.values()),
    )
    _execute(url, "INSERT INTO marts.spending VALUES (%s, %s)", (spending_id, spent_by))


def _rebuild(url: URL) -> None:
    """What dbt does first on its next run."""
    _execute(url, "TRUNCATE intermediate.int_uncategorized, marts.spending")


def _report() -> dict[str, Any]:
    """The constant input that EventBridge passes to the function."""
    return webhook.handler(json.loads('{"task": "report_uncategorized"}'), None)


Button = tuple[str, str]


def _messages(telegram: Telegram) -> list[tuple[int, str, list[Button]]]:
    """(chat, text, buttons) of the messages since the last look."""
    messages = []
    for sent in telegram.sent():
        assert sent["disable_notification"] is True
        markup = sent["reply_markup"]
        rows = (json.loads(markup) if isinstance(markup, str) else markup)["inline_keyboard"]
        assert all(len(row) == 1 for row in rows)
        messages.append((sent["chat_id"], sent["text"], [(row[0]["text"], row[0]["callback_data"]) for row in rows]))
    telegram.calls.clear()
    return messages


def _counts(telegram: Telegram) -> dict[int, str]:
    """The number in the text of each person's message."""
    messages = _messages(telegram)
    counts = {chat: text.rsplit(" ", 1)[1] for chat, text, _ in messages}
    assert len(counts) == len(messages)  # one message per person
    return counts


def _reported(url: URL) -> list[tuple[int, str]]:
    with connect(url) as conn:
        return conn.execute("SELECT user_id, key FROM app.uncategorized_reported ORDER BY user_id, key").fetchall()


# --- Once per purchase ---------------------------------------------------------------------

def test_new_purchases_are_told_once(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _listed(seeded_url, "card/f/1", "new shop", voucher="1")
    _listed(seeded_url, "bank/f/2", "plumber", "Family", spending_date=date(2026, 6, 2))

    assert _report() == {"sent": 1}
    [(chat, text, buttons)] = _messages(telegram)
    assert (chat, text) == (ADMIN, "❓ Новые покупки без категории: 2")
    assert [label for label, _ in buttons[:2]] == [
        "02.06.26 · \u2068plumber\u2069 · -10.00 ₪", "01.06.26 · \u2068new shop\u2069 · -10.00 ₪"
    ]
    assert buttons[2:] == [WHOLE_LIST]

    assert _report() == {"sent": 0}
    assert telegram.sent() == []

    _listed(seeded_url, "card/f/3", "new shop", voucher="3")
    assert _report() == {"sent": 1}
    assert _counts(telegram) == {ADMIN: "1"}


def test_the_buttons_open_the_screens_of_the_list(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _listed(seeded_url, "card/f/1", "new shop", voucher="1")
    _report()
    [(_, _, buttons)] = _messages(telegram)

    user = {"id": ADMIN, "is_bot": False, "first_name": "Test", "language_code": "ru"}
    message = {"message_id": 900, "date": 1, "chat": {"id": ADMIN, "type": "private"}, "text": "?"}
    for update_id, (_, data) in enumerate(buttons, start=1):
        query = {"id": "1", "from": user, "chat_instance": "1", "data": data, "message": message}
        webhook.handler(request({"update_id": update_id, "callback_query": query}), None)

    category, whole_list = [edit["text"] for edit in telegram.sent("editMessageText")]
    assert "new shop" in category and category.endswith("Какая это категория?")
    assert whole_list == get_text("uncategorized_header", "ru", count="1")


def test_a_statement_loaded_again_is_not_news(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _listed(seeded_url, "card/f/1", "new shop", voucher="1")
    _listed(seeded_url, "bank/f/1", "plumber", "Family", amount="-10.50")
    _report()
    assert _counts(telegram) == {ADMIN: "2"}

    _rebuild(seeded_url)
    _listed(seeded_url, "card/other/7", "New Shop Ltd", voucher="1", spending_date=date(2026, 6, 3))
    _listed(seeded_url, "bank/other/8", "plumber", "Family", amount="-10.5")
    assert _report() == {"sent": 0}


def test_payments_of_one_purchase_are_one(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _listed(seeded_url, "card/f/1", "sofa", voucher="1", purchase_vouchers=["1", "2", None])
    _listed(seeded_url, "card/f/2", "sofa", voucher="2", purchase_vouchers=["1", "2", None])
    _report()
    assert _counts(telegram) == {ADMIN: "1"}
    assert _reported(seeded_url) == [(ADMIN, "1"), (ADMIN, "2")]

    # The next statement brings one more payment, and the first one is not in the list any more.
    _rebuild(seeded_url)
    _listed(seeded_url, "card/g/1", "sofa", voucher="3", purchase_vouchers=["3", "2"])
    assert _report() == {"sent": 0}


def test_rows_without_a_voucher_that_look_the_same_are_one(
    telegram: Telegram, dbt_tables: None, seeded_url: URL
) -> None:
    for number in (1, 2):
        _listed(seeded_url, f"bank/f/{number}", "plumber", "Family")
    _listed(seeded_url, "bank/f/3", "plumber", "Family", amount=-11)
    _report()
    assert _counts(telegram) == {ADMIN: "2"}


def test_what_got_a_category_since_the_dbt_run_is_left_out(
    telegram: Telegram, dbt_tables: None, seeded_url: URL
) -> None:
    _listed(seeded_url, "card/f/1", "testcoffee", voucher="1")  # the household has a rule for it
    _listed(seeded_url, "card/f/2", "new shop", voucher="2")
    _execute(
        seeded_url, "INSERT INTO app.purchase_categories (voucher, category_id) VALUES ('2', %s)", (CATEGORY_RESTAURANTS,)
    )
    assert _report() == {"sent": 0}
    assert _reported(seeded_url) == []


def test_ten_buttons_at_most(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    for day in range(1, 13):
        _listed(seeded_url, f"card/f/{day}", f"shop {day}", OTHER_NAME, voucher=str(day), spending_date=date(2026, 6, day))
    _report()
    admin, other = _messages(telegram)
    for _, text, buttons in (admin, other):
        assert text.endswith(": 12")
        assert [label[:2] for label, _ in buttons[:10]] == [f"{day:02}" for day in range(12, 2, -1)]
    assert admin[2][10:] == [WHOLE_LIST] and other[2][10:] == []

    assert _report() == {"sent": 0}  # the two without a button were counted


def test_nothing_happens_before_the_first_dbt_run(telegram: Telegram) -> None:
    assert _report() == {"sent": 0}
    assert telegram.sent() == []


# --- Who gets what -------------------------------------------------------------------------

def test_the_admin_gets_everything_and_the_others_their_own(
    telegram: Telegram, dbt_tables: None, seeded_url: URL
) -> None:
    _listed(seeded_url, "card/f/1", "admins shop", ADMIN_NAME, voucher="1")
    _listed(seeded_url, "card/f/2", "others shop", OTHER_NAME, voucher="2")
    _listed(seeded_url, "card/f/3", "shared shop", "Family", voucher="3")
    _listed(seeded_url, "cash/4", "unknown", None)

    assert _report() == {"sent": 2}
    (admin, admin_text, _), (other, other_text, buttons) = _messages(telegram)
    assert (admin, admin_text[-1], other, other_text[-1]) == (ADMIN, "4", OTHER, "1")
    [(label, _)] = buttons  # no button for the whole list
    assert "others shop" in label


def test_a_family_purchase_is_only_for_the_admin(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _listed(seeded_url, "bank/f/1", "plumber", "Family")
    _report()
    assert _counts(telegram) == {ADMIN: "1"}


def test_a_user_without_a_card_gets_nothing(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _execute(seeded_url, "UPDATE budget.accounts SET owner_id = NULL WHERE owner_id = %s", (OTHER,))
    _listed(seeded_url, "card/f/1", "others shop", OTHER_NAME, voucher="1")
    _listed(seeded_url, "cash/2", "unknown", None)
    _report()
    assert _counts(telegram) == {ADMIN: "2"}


def test_the_first_card_names_its_owner(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    """As in own_cards of stg_manual.sql."""
    _execute(
        seeded_url, "INSERT INTO budget.accounts (name, type, owner_id) VALUES ('{\"en\": \"Second\"}', 'card', %s)", (OTHER,)
    )
    _listed(seeded_url, "card/f/1", "others shop", OTHER_NAME, voucher="1")
    _listed(seeded_url, "card/f/2", "others shop", "Second", voucher="2")
    _report()
    assert _counts(telegram) == {ADMIN: "2", OTHER: "1"}


def test_somebody_who_is_not_allowed_gets_nothing(
    telegram: Telegram, dbt_tables: None, seeded_url: URL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Config, "ALLOWED_USER_IDS", [ADMIN])
    _listed(seeded_url, "card/f/1", "others shop", OTHER_NAME, voucher="1")
    _report()
    assert _counts(telegram) == {ADMIN: "1"}


# --- Failures ------------------------------------------------------------------------------

@pytest.mark.parametrize(("blocked", "reached"), [(ADMIN, OTHER), (OTHER, ADMIN)])
def test_a_failed_message_does_not_stop_the_other_one(
    telegram: Telegram, dbt_tables: None, seeded_url: URL, caplog: pytest.LogCaptureFixture, blocked: int, reached: int
) -> None:
    _listed(seeded_url, "card/f/1", "others shop", OTHER_NAME, voucher="1")
    telegram.blocked = {blocked}
    with pytest.raises(ReportError, match="Not sent: 1, sent: 1"):
        _report()
    assert _counts(telegram) == {reached: "1"}
    assert _reported(seeded_url) == [(reached, "1")]
    assert "others shop" not in caplog.text and str(blocked) not in caplog.text

    telegram.blocked = set()
    assert _report() == {"sent": 1}  # only the failed one
    assert _counts(telegram) == {blocked: "1"}


def test_nothing_is_remembered_if_no_message_is_sent(telegram: Telegram, dbt_tables: None, seeded_url: URL) -> None:
    _listed(seeded_url, "card/f/1", "others shop", OTHER_NAME, voucher="1")
    telegram.blocked = {ADMIN, OTHER}
    with pytest.raises(ReportError):
        _report()
    assert _reported(seeded_url) == []


async def test_a_second_run_waits_for_the_first_one(
    db: psycopg.AsyncConnection, household: Household, seeded_url: URL
) -> None:
    _execute(seeded_url, DBT_TABLES)
    _listed(seeded_url, "card/f/1", "new shop", voucher="1")
    conninfo = seeded_url.set(drivername="postgresql").render_as_string(hide_password=False)
    async with await psycopg.AsyncConnection.connect(conninfo, **CONNECTION_KWARGS) as other:
        purchases = await uncategorized.list_unreported(db, ADMIN, everyone=True)
        second = asyncio.create_task(uncategorized.list_unreported(other, ADMIN, everyone=True))
        await asyncio.sleep(0.3)
        assert len(purchases) == 1 and not second.done()

        await uncategorized.mark_reported(db, ADMIN, purchases)
        await db.commit()
        assert await second == []


# --- The migration -------------------------------------------------------------------------

def test_what_is_in_the_list_before_the_migration_counts_as_told(
    telegram: Telegram, dbt_tables: None, seeded_url: URL
) -> None:
    """0011 has its own copy of the key, so this also checks that both are the same."""
    downgrade_to("0010", seeded_url)
    _listed(seeded_url, "card/f/1", "sofa", OTHER_NAME, voucher="1", purchase_vouchers=["1", "2", None])
    _listed(seeded_url, "card/f/2", "no voucher", OTHER_NAME, rule_name=None, purchase_vouchers=[None])
    _listed(seeded_url, "bank/f/1", "plumber", "Family", amount="-10.50")
    _listed(seeded_url, "bank/f/2", "plumber", "Family", amount="-10.50")
    _listed(seeded_url, "cash/1", "bread", OTHER_NAME, rule_name="BREAD")

    upgrade_to("0011", seeded_url)
    assert _report() == {"sent": 0}

    _listed(seeded_url, "card/f/3", "new shop", OTHER_NAME, voucher="3")
    _report()
    assert _counts(telegram) == {ADMIN: "1", OTHER: "1"}


def test_the_migration_works_without_the_tables_of_dbt(create_database: Callable[[], URL]) -> None:
    url = create_database()
    run_migrations(url, max_retries=1)
    assert _reported(url) == []


def test_the_migration_reverses_cleanly(create_database: Callable[[], URL]) -> None:
    before_url, url = create_database(), create_database()
    upgrade_to("0010", before_url)
    upgrade_to("0011", url)
    downgrade_to("0010", url)
    with connect(url) as downgraded, connect(before_url) as before:
        assert schema_snapshot(downgraded, "app") == schema_snapshot(before, "app")

