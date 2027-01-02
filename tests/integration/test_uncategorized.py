"""/uncategorized: the list from dbt and the category for a whole shop or for one purchase (#153).

dbt does not run here: its table is made by hand, with the columns of int_uncategorized.sql that the bot reads.
"""
from collections.abc import AsyncIterator
from datetime import date
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg
import pytest
from sqlalchemy.engine import URL

from bot.handlers.inline_menu import inline_menu_handler
from bot.handlers.uncategorized import uncategorized_handler
from bot.texts import get_text
from db import pool, uncategorized
from tests.integration.conftest import CATEGORY_RESTAURANTS, CATEGORY_SALARY, Household

CATEGORY_SWEETS = 17


@pytest.fixture(autouse=True)
async def open_pool(seeded_url: URL) -> AsyncIterator[None]:
    await pool.open_pool(psycopg.conninfo.make_conninfo(
        host=seeded_url.host, port=seeded_url.port, user=seeded_url.username,
        password=seeded_url.password, dbname=seeded_url.database,
    ), min_size=1, max_size=2)
    yield
    await pool.close_pool()


@pytest.fixture
async def dbt_table(db: psycopg.AsyncConnection, household: Household) -> None:
    await db.execute("CREATE SCHEMA intermediate")
    await db.execute(
        "CREATE TABLE intermediate.int_uncategorized (spending_id text, spending_date date, amount numeric, source text, "
        "item_name text, rule_name text, voucher text, purchase_vouchers text[], transaction_id integer, "
        "user_id bigint, message_id bigint, item_no integer)"
    )
    await db.commit()


async def _listed(db: psycopg.AsyncConnection, spending_id: str, name: str, **columns: Any) -> None:
    """A row of the dbt table. A card purchase gets its own voucher as the only one."""
    row: dict[str, Any] = {
        "spending_id": spending_id, "spending_date": date(2026, 6, 1), "amount": -10, "source": spending_id.split("/")[0],
        "item_name": name, "rule_name": name.upper(),
    } | columns
    if "voucher" in row:
        row.setdefault("purchase_vouchers", [row["voucher"]])
    await db.execute(
        f"INSERT INTO intermediate.int_uncategorized ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})",
        tuple(row.values()),
    )
    await db.commit()


async def _typed(db: psycopg.AsyncConnection, household: Household, name: str, *, in_raw: bool = True) -> int:
    """A typed entry in the ledger, and in raw_bot and the dbt table too."""
    key = (household.user_id, 10, 1) if in_raw else (household.user_id, None, None)
    if in_raw:
        await db.execute(
            "INSERT INTO raw.raw_bot (user_id, message_id, item_no, raw_text, expense_date, item_name, amount, account, "
            "account_id, sent_at) VALUES (%s, %s, %s, 't', '2026-06-01', %s, 10, 'cash', 1, now())", (*key, name),
        )
    row = await (await db.execute(
        "INSERT INTO transactions (user_id, message_id, item_no, account_id, amount, description, date, source_type) "
        "VALUES (%s, %s, %s, %s, -10, %s, '2026-06-01', 'manual_text') RETURNING id",
        (*key, household.cash_account, name),
    )).fetchone()
    columns = {"user_id": key[0], "message_id": 10, "item_no": 1} if in_raw else {"transaction_id": row["id"]}
    await _listed(db, f"cash/{name}", name, **columns)
    return row["id"]


def _update(data: str | None = None) -> MagicMock:
    update = MagicMock()
    update.callback_query = AsyncMock()
    update.callback_query.data = data
    update.effective_message.reply_text = AsyncMock()
    update.effective_user.language_code = "en"
    return update


Screen = tuple[str, list[list[tuple[str, str]]]]


def _screen(call: Any) -> Screen:
    """The text and the buttons (text, callback data) of a message."""
    markup = call.kwargs["reply_markup"]
    rows = [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard] if markup else []
    assert call.kwargs["parse_mode"] == "HTML"
    assert all(len(data.encode()) <= 64 for row in rows for _, data in row)
    return call.args[0], rows


async def _command() -> Screen:
    update = _update()
    with patch("bot.handlers.uncategorized.check_access", new_callable=AsyncMock, return_value=True):
        await uncategorized_handler(update, MagicMock())
    update.effective_message.reply_text.assert_awaited_once()
    return _screen(update.effective_message.reply_text.call_args)


async def _press(data: str) -> Screen:
    update = _update(data)
    with patch("bot.handlers.inline_menu.check_access", new_callable=AsyncMock, return_value=True):
        await inline_menu_handler(update, MagicMock())
    update.callback_query.edit_message_text.assert_awaited_once()
    return _screen(update.callback_query.edit_message_text.call_args)


async def _choose(scope: str, category_id: int = CATEGORY_SWEETS) -> Screen:
    """Goes through all the steps for the first purchase of the list."""
    _, [[(_, purchase)], *_] = await _command()
    _, categories = await _press(purchase)
    [category] = [data for row in categories for _, data in row if data.split(":")[2:3] == [str(category_id)]]
    _, scopes = await _press(category)
    [choice] = [data for row in scopes for _, data in row if data.startswith(scope)]
    return await _press(choice)


async def _names(db: psycopg.AsyncConnection) -> list[str]:
    names = [row["item_name"] for row in await uncategorized.list_open(db)]
    await db.commit()
    return names


async def _all(db: psycopg.AsyncConnection, query: str) -> list[tuple]:
    rows = [tuple(row.values()) for row in await (await db.execute(query)).fetchall()]
    await db.commit()
    return rows


RULE = "SELECT category_id, match_type FROM app.merchant_rules WHERE pattern = 'NEW SHOP'"
CHOICES = "SELECT voucher, category_id FROM app.purchase_categories"
ACTIONS = "SELECT message_id, item_no, action, value FROM raw.raw_bot_actions"


# --- The list ------------------------------------------------------------------------------

async def test_the_list_is_not_ready_before_the_first_dbt_run(household: Household) -> None:
    assert await _command() == (get_text("uncategorized_not_ready", "en"), [])
    assert (await _press("unc_tx:0123456789ab:0"))[0].endswith(get_text("uncategorized_not_ready", "en"))


async def test_an_empty_list_says_so(dbt_table: None) -> None:
    assert await _command() == (get_text("uncategorized_empty", "en"), [])


async def test_pages_of_five_newest_first(db: psycopg.AsyncConnection, dbt_table: None) -> None:
    for day in range(1, 13):
        await _listed(db, f"card/f/{day}", f"shop {day}", spending_date=date(2026, 6, day), voucher=str(day))

    text, first = await _command()
    assert "12" in text
    assert [row[0][0] for row in first[:5]] == [f"{day:02}.06.26 · \u2068shop {day}\u2069 · -10.00 ₪" for day in range(12, 7, -1)]
    assert first[5] == [("1/3", "ignore"), ("➡️", "unc_page:1")]

    _, last = await _press("unc_page:2")
    assert [row[0][0][11:] for row in last[:2]] == ["\u2068shop 2\u2069 · -10.00 ₪", "\u2068shop 1\u2069 · -10.00 ₪"]
    assert last[2] == [("⬅️", "unc_page:1"), ("3/3", "ignore")]
    assert (await _press("unc_page:9"))[1] == last  # fewer pages by now: the last one


async def test_names_are_escaped_in_the_message_and_cut_on_the_button(
    db: psycopg.AsyncConnection, dbt_table: None
) -> None:
    name = "<b>A & B</b> " + "x" * 300
    await _listed(db, "card/f/1", name, voucher="1")

    _, [[(label, purchase)]] = await _command()
    assert "<b>A & B</b>" in label and label.endswith("…\u2069 · -10.00 ₪")
    text, _ = await _press(purchase)
    assert "&lt;b&gt;A &amp; B&lt;/b&gt;" in text


async def test_what_got_a_category_since_the_dbt_run_is_left_out(
    db: psycopg.AsyncConnection, household: Household, dbt_table: None
) -> None:
    await _listed(db, "card/f/1", "testcoffee", voucher="1")  # the household has a rule for it
    await _listed(db, "card/f/2", "sofa", voucher="2", purchase_vouchers=["2", "3"])
    await _listed(db, "card/f/3", "sofa", voucher="3", purchase_vouchers=["2", "3"])
    await _listed(db, "card/f/4", "fuel", voucher="4")
    await _typed(db, household, "bread")
    await db.execute(
        "INSERT INTO app.merchant_rules (pattern, category_id, match_type, min_abs_amount) VALUES ('FUEL', 26, 'contains', 100)"
    )
    assert await _names(db) == ["sofa", "sofa", "fuel", "bread"]  # a rule by amount says nothing about this one

    await uncategorized.set_purchase_category(db, "3", CATEGORY_SWEETS)
    assert await _names(db) == ["fuel", "bread"]  # one choice for all payments of a purchase

    await db.execute(
        "INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action) VALUES (%s, 10, 1, 'delete')",
        (household.user_id,),
    )
    assert await _names(db) == ["fuel"]


async def test_an_older_entry_follows_the_ledger_and_not_the_rules(
    db: psycopg.AsyncConnection, household: Household, dbt_table: None
) -> None:
    """dbt takes its category from the ledger, so with a rule alone it would be back the next day."""
    tx_id = await _typed(db, household, "testcoffee", in_raw=False)
    assert await _names(db) == ["testcoffee"]

    await db.execute("UPDATE transactions SET category_id = 17 WHERE id = %s", (tx_id,))
    assert await _names(db) == []


# --- The choice ----------------------------------------------------------------------------

async def test_the_whole_shop_gets_an_exact_rule(db: psycopg.AsyncConnection, dbt_table: None) -> None:
    await _listed(db, "card/f/1", "new shop", voucher="1")
    await _listed(db, "card/f/2", "new shop", voucher="2")
    await _listed(db, "card/f/3", "other shop", voucher="3")

    text, [[(label, _)]] = await _choose("unc_shop")

    assert text.startswith(get_text("category_saved_shop", "en")) and "other shop" in label
    assert await _all(db, RULE) == [(CATEGORY_SWEETS, "exact")]
    assert await _all(db, CHOICES) == []


async def test_one_card_purchase_is_kept_by_its_voucher(db: psycopg.AsyncConnection, dbt_table: None) -> None:
    await _listed(db, "card/f/1", "new shop", voucher="1")
    await _listed(db, "card/f/2", "new shop", voucher="2")

    text, rows = await _choose("unc_one")

    assert text.startswith(get_text("category_saved_one", "en")) and len(rows) == 1
    assert await _all(db, CHOICES) == [("1", CATEGORY_SWEETS)]
    assert await _all(db, RULE) == []


async def test_a_bit_transfer_gets_a_rule_for_its_recipient(db: psycopg.AsyncConnection, dbt_table: None) -> None:
    await _listed(db, "card/f/1", "Carol", rule_name="CAROL", voucher="1")
    await _choose("unc_shop")
    assert await _all(db, "SELECT category_id FROM app.merchant_rules WHERE pattern = 'CAROL'") == [(CATEGORY_SWEETS,)]


async def test_a_bit_transfer_to_an_unknown_recipient_has_only_this_purchase(
    db: psycopg.AsyncConnection, dbt_table: None
) -> None:
    """All such transfers have the same text, so dbt gives no name for a rule."""
    await _listed(db, "card/f/1", "העברה בBIT", rule_name=None, voucher="1")
    await _listed(db, "card/f/2", "העברה בBIT", rule_name=None, voucher="2")
    _, [[(_, purchase)], _] = await _command()

    _, scopes = await _press(f"unc_cat:{purchase.split(':')[1]}:{CATEGORY_SWEETS}:0")
    assert [row[0][1].split(":")[0] for row in scopes] == ["unc_one", "unc_tx"]

    _, rows = await _choose("unc_one")
    assert len(rows) == 1  # the other transfer is still there
    assert await _all(db, CHOICES) == [("1", CATEGORY_SWEETS)]


async def test_a_bank_transfer_has_only_the_whole_shop(db: psycopg.AsyncConnection, dbt_table: None) -> None:
    await _listed(db, "bank/f/1", "plumber", rule_name="NEW SHOP")
    _, [[(_, purchase)]] = await _command()

    _, scopes = await _press(f"unc_cat:{purchase.split(':')[1]}:{CATEGORY_SWEETS}:0")
    assert [row[0][1].split(":")[0] for row in scopes] == ["unc_shop", "unc_tx"]

    assert await _choose("unc_shop") == (
        f"{get_text('category_saved_shop', 'en')}\n\n{get_text('uncategorized_empty', 'en')}", []
    )
    assert await _all(db, RULE) == [(CATEGORY_SWEETS, "exact")]


@pytest.mark.parametrize("scope, action, categories", [
    ("unc_one", "set_category", (None, CATEGORY_SALARY)),
    ("unc_shop", "set_category_shop", (CATEGORY_SALARY, None)),
])
async def test_a_typed_entry_changes_in_the_ledger_with_an_action(
    db: psycopg.AsyncConnection, household: Household, dbt_table: None,
    scope: str, action: str, categories: tuple[int | None, int | None],
) -> None:
    await _typed(db, household, "new shop")

    await _choose(scope, CATEGORY_SALARY)

    assert await _all(db, "SELECT category_id, manual_category_id, amount FROM transactions") == [(*categories, 10)]
    assert await _all(db, ACTIONS) == [(10, 1, action, str(CATEGORY_SALARY))]
    assert await _all(db, RULE) == ([(CATEGORY_SALARY, "exact")] if scope == "unc_shop" else [])
    assert await _names(db) == []


async def test_the_whole_shop_also_fills_the_older_entries_of_everyone(
    db: psycopg.AsyncConnection, household: Household, dbt_table: None
) -> None:
    await _listed(db, "card/f/1", "new shop", voucher="1", spending_date=date(2026, 7, 1))
    await _typed(db, household, "New Shop", in_raw=False)
    await db.execute("UPDATE transactions SET user_id = %s", (household.other_user_id,))
    await db.commit()

    await _choose("unc_shop")

    assert await _all(db, "SELECT category_id FROM transactions") == [(CATEGORY_SWEETS,)]
    assert await _names(db) == []
    assert await _all(db, ACTIONS) == []


async def test_a_purchase_that_is_gone_is_not_saved(db: psycopg.AsyncConnection, dbt_table: None) -> None:
    await _listed(db, "card/f/1", "new shop", voucher="1")
    await _listed(db, "card/f/2", "other shop", voucher="2")
    _, [[(_, purchase)], _] = await _command()
    key = purchase.split(":")[1]
    # The statement came again, and another purchase has the same place in it.
    await db.execute("UPDATE intermediate.int_uncategorized SET rule_name = 'X', voucher = '9' WHERE voucher = '1'")
    await db.commit()

    for data in (purchase, f"unc_cat:{key}:{CATEGORY_RESTAURANTS}:0", f"unc_shop:{key}:{CATEGORY_RESTAURANTS}:0",
                 f"unc_one:{key}:{CATEGORY_RESTAURANTS}:0"):
        text, rows = await _press(data)
        assert text.startswith(get_text("uncategorized_gone", "en")) and len(rows) == 2

    assert await _all(db, RULE) == [] and await _all(db, CHOICES) == []
