"""Changing a category from the bot's menu: this purchase only, or the whole shop (#109)."""
from collections.abc import AsyncIterator, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import psycopg
import pytest
from sqlalchemy.engine import URL

from bot.db_migrate import downgrade_to, upgrade_to
from bot.handlers.inline_menu import inline_menu_handler
from budget_core.categorize import clean_name
from db import merchant_rules, pool, transactions
from tests.integration.conftest import CATEGORY_RESTAURANTS, CATEGORY_SALARY, Household, connect
from tests.integration.schema_snapshot import schema_snapshot

CATEGORY_SWEETS = 17


@pytest.fixture
async def open_pool(seeded_url: URL) -> AsyncIterator[None]:
    await pool.open_pool(psycopg.conninfo.make_conninfo(
        host=seeded_url.host, port=seeded_url.port, user=seeded_url.username,
        password=seeded_url.password, dbname=seeded_url.database,
    ), min_size=1, max_size=2)
    yield
    await pool.close_pool()


async def _insert(
    db: psycopg.AsyncConnection, household: Household, category_id: int | None, description: str = "TESTMERCHANT",
) -> int:
    row = await (await db.execute(
        "INSERT INTO transactions (user_id, account_id, category_id, amount, description, date, source_type) "
        "VALUES (%s, %s, %s, -10, %s, now(), 'import_xls') RETURNING id",
        (household.user_id, household.own_card_account, category_id, description),
    )).fetchone()
    await db.commit()
    return row["id"]


async def _press(data: str) -> MagicMock:
    update = MagicMock()
    update.callback_query = AsyncMock()
    update.callback_query.data = data
    update.effective_user.language_code = "ru"
    context = MagicMock()
    context.bot = AsyncMock()
    with patch("bot.handlers.inline_menu.check_access", new_callable=AsyncMock, return_value=True):
        await inline_menu_handler(update, context)
    return update


async def _row(db: psycopg.AsyncConnection, tx_id: int) -> tuple:
    row = await (await db.execute(
        "SELECT category_id, manual_category_id, amount FROM transactions WHERE id = %s", (tx_id,)
    )).fetchone()
    return tuple(row.values())


async def _rules(db: psycopg.AsyncConnection) -> dict[str, int]:
    rows = await (await db.execute("SELECT pattern, category_id FROM app.merchant_rules")).fetchall()
    return {r["pattern"]: r["category_id"] for r in rows}


async def test_picking_a_category_only_asks_for_the_scope(
    db: psycopg.AsyncConnection, household: Household, open_pool: None
) -> None:
    tx_id = await _insert(db, household, CATEGORY_RESTAURANTS)

    update = await _press(f"save_cat:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:0")

    keyboard = update.callback_query.edit_message_reply_markup.call_args.kwargs["reply_markup"].inline_keyboard
    assert [row[0].callback_data for row in keyboard] == [
        f"cat_one:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:0",
        f"cat_shop:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:0",
        f"set_cat:{tx_id}:{tx_id}:0",
    ]
    assert await _row(db, tx_id) == (CATEGORY_RESTAURANTS, None, -10)


async def test_this_purchase_only_leaves_the_automatic_category_and_the_rule(
    db: psycopg.AsyncConnection, household: Household, open_pool: None
) -> None:
    tx_id = await _insert(db, household, CATEGORY_RESTAURANTS)
    other = await _insert(db, household, None)
    rules = await _rules(db)
    await db.commit()

    await _press(f"cat_one:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    assert await _row(db, tx_id) == (CATEGORY_RESTAURANTS, CATEGORY_SWEETS, -10)
    assert await _row(db, other) == (None, None, -10)
    assert await _rules(db) == rules


async def test_the_whole_shop_changes_the_rule_and_replaces_a_manual_category(
    db: psycopg.AsyncConnection, household: Household, open_pool: None
) -> None:
    tx_id = await _insert(db, household, CATEGORY_RESTAURANTS)
    await transactions.set_manual_category(db, tx_id, CATEGORY_SALARY, 10)
    await db.commit()

    await _press(f"cat_shop:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    assert await _row(db, tx_id) == (CATEGORY_SWEETS, None, -10)
    assert (await _rules(db))["TESTMERCHANT"] == CATEGORY_SWEETS  # the existing rule, not a second one


async def test_the_whole_shop_fills_in_only_its_own_uncategorized_rows(
    db: psycopg.AsyncConnection, household: Household, open_pool: None
) -> None:
    tx_id = await _insert(db, household, CATEGORY_RESTAURANTS)
    same_shop = await _insert(db, household, None, "TESTMERCHANT 12")
    already_set = await _insert(db, household, CATEGORY_SALARY)
    other_shop = await _insert(db, household, None, "TESTMERCHANT REPAIRS")

    await _press(f"cat_shop:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    assert await _row(db, same_shop) == (CATEGORY_SWEETS, None, -10)
    assert await _row(db, already_set) == (CATEGORY_SALARY, None, -10)
    assert await _row(db, other_shop) == (None, None, -10)


@pytest.mark.parametrize("statement_text", ["TESTMERCHANT 12", "New-Shop 7 בע\"מ"])
async def test_the_whole_shop_applies_to_the_next_statement(
    db: psycopg.AsyncConnection, household: Household, open_pool: None, statement_text: str
) -> None:
    """Statement text is matched on its cleaned name, so the rule must be saved under that name."""
    tx_id = await _insert(db, household, CATEGORY_RESTAURANTS, statement_text)

    await _press(f"cat_shop:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    shop = clean_name(statement_text, await merchant_rules.get_names(db))
    assert shop != statement_text
    assert (await _rules(db))[shop] == CATEGORY_SWEETS


async def test_a_bit_transfer_is_learned_with_its_comment(
    db: psycopg.AsyncConnection, household: Household, open_pool: None
) -> None:
    """The text is the same for every recipient: a rule on it alone would catch all of them."""
    tx_id = await _insert(db, household, None, "העברה בBIT")
    await db.execute("UPDATE transactions SET comment = 'Alice' WHERE id = %s", (tx_id,))
    await db.commit()

    await _press(f"cat_shop:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    rules = await _rules(db)
    assert rules["העברה בBIT ALICE"] == CATEGORY_SWEETS
    assert "העברה בBIT" not in rules


@pytest.mark.parametrize("scope, expected", [("cat_one", [("77", CATEGORY_SWEETS), ("88", 19)]), ("cat_shop", [("88", 19)])])
async def test_a_later_choice_replaces_the_one_from_uncategorized(
    db: psycopg.AsyncConnection, household: Household, open_pool: None, scope: str, expected: list[tuple[str, int]]
) -> None:
    """dbt puts app.purchase_categories before the ledger, so the choice made there must follow."""
    tx_id = await _insert(db, household, None)
    await db.execute("UPDATE transactions SET external_id = 'isracard_0077' WHERE id = %s", (tx_id,))
    await db.execute("INSERT INTO app.purchase_categories (voucher, category_id) VALUES ('77', 19), ('88', 19)")
    await db.commit()

    await _press(f"{scope}:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    rows = await (await db.execute("SELECT voucher, category_id FROM app.purchase_categories ORDER BY voucher")).fetchall()
    assert [tuple(row.values()) for row in rows] == expected


@pytest.mark.parametrize("external_id", [None, "leumi_77", "isracard_000"])
async def test_a_row_without_a_voucher_writes_no_purchase_category(
    db: psycopg.AsyncConnection, household: Household, open_pool: None, external_id: str | None
) -> None:
    tx_id = await _insert(db, household, None)
    await db.execute("UPDATE transactions SET external_id = %s WHERE id = %s", (external_id, tx_id))
    await db.commit()

    await _press(f"cat_one:{tx_id}:{CATEGORY_SWEETS}:{tx_id}:")

    assert await _row(db, tx_id) == (None, CATEGORY_SWEETS, -10)
    assert await (await db.execute("SELECT * FROM app.purchase_categories")).fetchall() == []


async def test_a_row_with_only_a_manual_category_is_not_uncategorized(
    db: psycopg.AsyncConnection, household: Household
) -> None:
    by_hand, without = await _insert(db, household, None), await _insert(db, household, None)
    await transactions.set_manual_category(db, by_hand, CATEGORY_SWEETS, -10)

    assert [t["id"] for t in await transactions.list_uncategorized(db)] == [without]


def test_downgrade_keeps_the_category_the_user_sees(create_database: Callable[[], URL]) -> None:
    before_url, url = create_database(), create_database()
    upgrade_to("0006", before_url)
    upgrade_to("0007", url)
    with connect(url) as conn:
        conn.execute("INSERT INTO budget.categories (id, name) VALUES (17, '{}'), (18, '{}')")
        conn.execute(
            "INSERT INTO budget.transactions (amount, date, category_id, manual_category_id) "
            "VALUES (-1, now(), 18, 17), (-2, now(), 18, NULL)"
        )
        conn.commit()

    downgrade_to("0006", url)

    with connect(url) as downgraded, connect(before_url) as before:
        assert schema_snapshot(downgraded) == schema_snapshot(before)
        rows = downgraded.execute("SELECT amount, category_id FROM budget.transactions ORDER BY amount DESC").fetchall()
        assert rows == [(-1, 17), (-2, 18)]
