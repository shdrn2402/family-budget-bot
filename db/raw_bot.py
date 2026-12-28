"""What the user typed (`raw.raw_bot`) and changed in it later (`raw.raw_bot_actions`).

Rows are only added. A row of `transactions` leads to its typed entry by user_id, message_id and item_no.
"""
from datetime import date, datetime
from decimal import Decimal
from enum import Enum

from psycopg import AsyncConnection


class Action(Enum):
    SET_CATEGORY = "set_category"  # the category id, for one purchase
    SET_CATEGORY_SHOP = "set_category_shop"  # the category id, for the whole shop
    SET_AMOUNT = "set_amount"  # the amount as typed
    SET_NAME = "set_name"  # the new name
    DELETE = "delete"  # no value


async def insert_entry(
    conn: AsyncConnection,
    *,
    user_id: int,
    message_id: int,
    item_no: int,
    raw_text: str,
    expense_date: date,
    item_name: str,
    amount: float | Decimal,
    account: str,
    account_id: int,
    comment: str | None,
    sent_at: datetime,
) -> None:
    """One purchase of a message. `raw_text` is the whole message, `amount` and `account` are as typed."""
    await conn.execute(
        """
        INSERT INTO raw.raw_bot (user_id, message_id, item_no, raw_text, expense_date, item_name, amount,
                                 account, account_id, comment, sent_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
        """,
        (user_id, message_id, item_no, raw_text, expense_date, item_name, amount,
         account, account_id, comment, sent_at),
    )


async def add_action(conn: AsyncConnection, entry: dict | None, action: Action, value: str | None = None) -> None:
    """
    `entry` is what an edit in db/transactions.py returns. Nothing is written if the row is gone
    or was not typed in (a statement purchase, or a row older than these tables).
    """
    if entry is None or entry["message_id"] is None:
        return
    await conn.execute(
        "INSERT INTO raw.raw_bot_actions (user_id, message_id, item_no, action, value) VALUES (%s, %s, %s, %s, %s);",
        (entry["user_id"], entry["message_id"], entry["item_no"], action.value, value),
    )
