from dataclasses import dataclass
from typing import Optional
import psycopg
from db import categories, merchant_rules, raw_bot, transactions
import zoneinfo
from datetime import datetime, date
from bot.config import Config
from bot.services.entry_checks import Entry

def get_local_date(moment: datetime | None = None) -> date:
    """The date of a moment (by default, now) in the configured local timezone."""
    tz = zoneinfo.ZoneInfo(Config.BOT_TIMEZONE)
    return (moment.astimezone(tz) if moment else datetime.now(tz)).date()


INCOME_KEYWORDS = ['доход', 'зарплата', 'подработка', 'премия', 'плюс', 'income', 'salary']

def resolve_amount_sign(amount: float, parent_id: int | None) -> float:
    """
    Determine the sign of the amount based on the category's parent.
    parent_id 1 = Income (Always positive)
    parent_id 2 = Transfer (Preserve original sign)
    all others  = Expense (Always negative)
    """
    if parent_id == 1:
        return abs(amount)
    elif parent_id == 2:
        return amount
    else:
        return -abs(amount)

async def resolve_category_from_alias(
    item_name: str, comment: str | None, conn: psycopg.AsyncConnection
) -> Optional[int]:
    """Find the category of a typed entry (app.merchant_rules)."""
    return await merchant_rules.find_category(conn, item_name, comment)

@dataclass(frozen=True)
class TypedMessage:
    user_id: int
    message_id: int
    text: str
    sent_at: datetime


async def save_expense_item(
    entry: Entry, category_id: int | None, message: TypedMessage, conn: psycopg.AsyncConnection, source_type: str
) -> dict:
    """
    Saves a checked entry: as it was typed (raw_bot) and in the ledger. The caller owns the transaction.
    Identifies income vs expense by the category.
    Returns {"id": int, "category_id": int | None, "db_amount": float, "status": str}.
    """
    await raw_bot.insert_entry(
        conn,
        user_id=message.user_id,
        message_id=message.message_id,
        item_no=entry.number,
        raw_text=message.text,
        expense_date=entry.day,
        item_name=entry.item_name,
        amount=entry.amount,
        account=entry.account,
        account_id=entry.account_id,
        comment=entry.comment,
        sent_at=message.sent_at,
    )

    status = 'confirmed' if entry.account_type == 'cash' else 'pending'
    parent_id = await categories.get_parent_id(conn, category_id) if category_id else None

    # If it matched no category but has income keywords, fallback to Other Income (13)
    if not category_id and any(word in entry.item_name.split() for word in INCOME_KEYWORDS):
        category_id = 13
        parent_id = 1

    db_amount = resolve_amount_sign(entry.amount, parent_id)

    tx_id = await transactions.insert_manual(
        conn,
        user_id=message.user_id,
        account_id=entry.account_id,
        category_id=category_id,
        amount=db_amount,
        description=entry.item_name,
        comment=entry.comment,
        day=entry.day,
        source_type=source_type,
        status=status,
        message_id=message.message_id,
        item_no=entry.number,
    )

    return {
        "id": tx_id,
        "category_id": category_id,
        "db_amount": db_amount,
        "status": status
    }
