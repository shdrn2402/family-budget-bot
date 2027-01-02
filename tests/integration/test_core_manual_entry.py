"""
Manual text entry against a real database: the checks that need it (bot/services/entry_checks.py, the
rest is in tests/test_entry_checks.py) and saving (bot/services/expense.py). Part of issue #11.

Tests named test_current_behaviour_... record known problems on purpose. A fix should
update them deliberately.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Any

import psycopg
import pytest

from bot.services.entry_checks import Entry, EntryError, Reason, check_message
from bot.services.expense import TypedMessage, get_local_date, resolve_category_from_alias, save_expense_item
from db import accounts
from tests.integration.conftest import (
    CATEGORY_INTERNAL_TRANSFER,
    CATEGORY_OTHER_INCOME,
    CATEGORY_RESTAURANTS,
    CATEGORY_SALARY,
    Household,
)


async def _transaction(db: psycopg.AsyncConnection, transaction_id: int) -> dict[str, Any]:
    row = await (await db.execute(
        "SELECT user_id, account_id, category_id, amount, description, comment, date::date AS day, "
        "source_type, status FROM transactions WHERE id = %s",
        (transaction_id,),
    )).fetchone()
    assert row is not None
    return row


# --- Checks ----------------------------------------------------------------------------

DAY = date(2026, 3, 1)


async def test_accounts_are_found_by_their_words(db: psycopg.AsyncConnection, household: Household) -> None:
    text = "testcoffee TestCash 25, sofa testbank 5000, lunch testtransit 500"
    checked = await check_message(text, household.user_id, db, DAY)

    assert checked.entries == (
        Entry(1, "testcoffee", 25.0, household.cash_account, "TestCash", "cash", None, DAY),
        Entry(2, "sofa", 5000.0, household.bank_account, "testbank", "card", None, DAY),
        Entry(3, "lunch", 500.0, household.transit_account, "testtransit", "transit", None, DAY),
    )


async def test_generic_card_word_resolves_to_the_users_own_card(
    db: psycopg.AsyncConnection, household: Household
) -> None:
    [mine] = (await check_message("testcoffee card 10", household.user_id, db, DAY)).entries
    [theirs] = (await check_message("testcoffee карта 10", household.other_user_id, db, DAY)).entries

    assert mine.account_id == household.own_card_account
    assert theirs.account_id == household.other_card_account


async def test_uploaders_own_card_account(db: psycopg.AsyncConnection, household: Household) -> None:
    """Used for the word "card" in typed entries."""
    assert (await accounts.find_owned_card(db, household.user_id))["id"] == household.own_card_account
    assert (await accounts.find_owned_card(db, household.other_user_id))["id"] == household.other_card_account
    assert await accounts.find_owned_card(db, 424242) is None


async def test_any_error_returns_only_the_errors(db: psycopg.AsyncConnection, household: Household) -> None:
    """All or nothing: with one wrong entry, no entry is returned for saving (#20, #115)."""
    text = "testcoffee testcash 25, testcoffee nosuchaccount 5, taxi 40"
    checked = await check_message(text, household.user_id, db, DAY)

    assert checked.entries == ()
    assert checked.errors == (
        EntryError(2, "testcoffee nosuchaccount 5", Reason.UNKNOWN_ACCOUNT, "nosuchaccount"),
        EntryError(3, "taxi 40", Reason.ACCOUNT_MISSING),
    )


async def test_the_category_comes_from_the_item_name(db: psycopg.AsyncConnection, household: Household) -> None:
    assert await resolve_category_from_alias("testcoffee", None, db) == CATEGORY_RESTAURANTS
    assert await resolve_category_from_alias("nosuchitem", None, db) is None


async def test_the_category_is_found_in_any_case(db: psycopg.AsyncConnection, household: Household) -> None:
    """#42 fixed: a typed name finds the rule learned from a statement ('TESTMERCHANT')."""
    assert await resolve_category_from_alias("testmerchant", None, db) == CATEGORY_RESTAURANTS
    assert await resolve_category_from_alias(" TestMerchant ", "", db) == CATEGORY_RESTAURANTS


async def test_a_rule_for_the_name_with_the_comment_comes_first(
    db: psycopg.AsyncConnection, household: Household
) -> None:
    """The same order as in stg_manual in dbt, whatever the priority of the rules."""
    await db.execute(
        "INSERT INTO app.merchant_rules (pattern, category_id, priority) VALUES ('TESTCOFFEE WITH ALICE', %s, 200)",
        (CATEGORY_SALARY,),
    )

    assert await resolve_category_from_alias("testcoffee", "with Alice", db) == CATEGORY_SALARY
    assert await resolve_category_from_alias("testcoffee", "with Bob", db) == CATEGORY_RESTAURANTS
    assert await resolve_category_from_alias("testcoffee", None, db) == CATEGORY_RESTAURANTS


# --- Saving ----------------------------------------------------------------------------

def _entry(household: Household, **overrides: Any) -> Entry:
    fields: dict[str, Any] = {
        "number": 1,
        "item_name": "testcoffee",
        "amount": 25.0,
        "account_id": household.cash_account,
        "account": "testcash",
        "account_type": "cash",
        "comment": None,
        "day": get_local_date(),
    }
    return Entry(**fields | overrides)


def _message(household: Household) -> TypedMessage:
    return TypedMessage(household.user_id, 10, "testcoffee testcash 25", datetime.now(timezone.utc))


async def test_cash_expense_is_confirmed_and_negative(db: psycopg.AsyncConnection, household: Household) -> None:
    result = await save_expense_item(_entry(household), CATEGORY_RESTAURANTS, _message(household), db, "manual_text")
    await db.commit()

    assert result["status"] == "confirmed"
    assert result["db_amount"] == -25.0
    row = await _transaction(db, result["id"])
    assert row == {
        "user_id": household.user_id,
        "account_id": household.cash_account,
        "category_id": CATEGORY_RESTAURANTS,
        "amount": -25,
        "description": "testcoffee",
        "comment": None,
        "day": get_local_date(),
        "source_type": "manual_text",
        "status": "confirmed",
    }


@pytest.mark.parametrize("account_type", ["card", "transit"])
async def test_non_cash_entries_are_pending(
    db: psycopg.AsyncConnection, household: Household, account_type: str
) -> None:
    """Anything that isn't a cash account waits for a statement to confirm it."""
    entry = _entry(household, account_type=account_type)
    result = await save_expense_item(entry, CATEGORY_RESTAURANTS, _message(household), db, "manual_text")
    assert result["status"] == "pending"


async def test_big_card_entry_is_pending(db: psycopg.AsyncConnection, household: Household) -> None:
    """A typed card expense of any size is stored and waits for the statement."""
    [entry] = (await check_message("sofa card 5000", household.user_id, db, DAY)).entries
    result = await save_expense_item(entry, CATEGORY_RESTAURANTS, _message(household), db, "manual_text")
    await db.commit()

    assert await _transaction(db, result["id"]) == {
        "user_id": household.user_id,
        "account_id": household.own_card_account,
        "category_id": CATEGORY_RESTAURANTS,
        "amount": -5000,
        "description": "sofa",
        "comment": None,
        "day": DAY,
        "source_type": "manual_text",
        "status": "pending",
    }


async def test_cash_income_is_confirmed_and_positive(db: psycopg.AsyncConnection, household: Household) -> None:
    [entry] = (await check_message("bonus testcash 200", household.user_id, db, DAY)).entries
    result = await save_expense_item(entry, CATEGORY_SALARY, _message(household), db, "manual_text")
    await db.commit()

    assert await _transaction(db, result["id"]) == {
        "user_id": household.user_id,
        "account_id": household.cash_account,
        "category_id": CATEGORY_SALARY,
        "amount": 200,
        "description": "bonus",
        "comment": None,
        "day": DAY,
        "source_type": "manual_text",
        "status": "confirmed",
    }


@pytest.mark.parametrize(
    ("category_id", "amount", "expected"),
    [
        (CATEGORY_SALARY, -1000.0, 1000.0),          # income: always positive
        (CATEGORY_INTERNAL_TRANSFER, -70.0, -70.0),  # transfer: sign kept
        (CATEGORY_INTERNAL_TRANSFER, 70.0, 70.0),
        (CATEGORY_RESTAURANTS, 25.0, -25.0),         # everything else: always negative
        (None, 25.0, -25.0),                         # no category: expense
    ],
)
async def test_amount_sign_follows_the_category_group(
    db: psycopg.AsyncConnection, household: Household, category_id: int | None, amount: float, expected: float
) -> None:
    entry = _entry(household, item_name="something", amount=amount)
    result = await save_expense_item(entry, category_id, _message(household), db, "manual_text")
    assert result["db_amount"] == expected


async def test_income_keyword_without_category_becomes_other_income(
    db: psycopg.AsyncConnection, household: Household
) -> None:
    entry = _entry(household, item_name="зарплата march", amount=5000)
    result = await save_expense_item(entry, None, _message(household), db, "manual_text")
    await db.commit()

    assert result["db_amount"] == 5000.0
    assert (await _transaction(db, result["id"]))["category_id"] == CATEGORY_OTHER_INCOME


async def test_explicit_date_and_comment_are_stored(db: psycopg.AsyncConnection, household: Household) -> None:
    day = get_local_date() - timedelta(days=2)
    entry = _entry(household, day=day, comment="with friends")
    result = await save_expense_item(entry, CATEGORY_RESTAURANTS, _message(household), db, "manual_voice")
    await db.commit()

    row = await _transaction(db, result["id"])
    assert (row["day"], row["comment"], row["source_type"]) == (day, "with friends", "manual_voice")
