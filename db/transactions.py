"""The ledger (`transactions`): typed entries and edits. It also holds the rows of old statement imports."""
from datetime import date
from decimal import Decimal

from psycopg import AsyncConnection

Amount = float | Decimal


# --- Reads ----------------------------------------------------------------------------

async def list_recent(conn: AsyncConnection, user_id: int, limit: int = 10, offset: int = 0) -> list[dict]:
    """The user's rows, newest first (id, description, amount, date, account_name)."""
    cur = await conn.execute(
        """
        SELECT t.id, t.description, t.amount, t.date, a.name AS account_name
        FROM transactions t
        LEFT JOIN accounts a ON t.account_id = a.id
        WHERE t.user_id = %s
        ORDER BY t.date DESC
        LIMIT %s OFFSET %s;
        """,
        (user_id, limit, offset),
    )
    return await cur.fetchall()


async def count(conn: AsyncConnection, user_id: int) -> int:
    cur = await conn.execute("SELECT COUNT(*) AS count FROM transactions WHERE user_id = %s;", (user_id,))
    row = await cur.fetchone()
    return row["count"] if row else 0


async def list_by_ids(conn: AsyncConnection, ids: list[int]) -> list[dict]:
    """The given rows (id, description, amount), by id."""
    cur = await conn.execute(
        "SELECT id, description, amount FROM transactions WHERE id = ANY(%s) ORDER BY id;", (ids,)
    )
    return await cur.fetchall()


async def get(conn: AsyncConnection, tx_id: int) -> dict | None:
    """
    One row (id, user_id, amount, description, comment, category_id, source_type, voucher), or None.
    The voucher is the key for app.purchase_categories, only for a purchase of an Isracard statement.
    """
    cur = await conn.execute(
        "SELECT id, user_id, amount, description, comment, category_id, source_type, "
        "CASE WHEN starts_with(external_id, 'isracard_') "
        "THEN nullif(ltrim(substr(external_id, length('isracard_') + 1), '0'), '') END AS voucher "
        "FROM transactions WHERE id = %s;",
        (tx_id,),
    )
    return await cur.fetchone()


async def list_uncategorized(conn: AsyncConnection, user_id: int | None = None) -> list[dict]:
    """Rows without any category, of one user or of everyone, newest first (id, description, amount, date)."""
    cur = await conn.execute(
        "SELECT id, description, amount, date FROM transactions "
        "WHERE category_id IS NULL AND manual_category_id IS NULL "
        "AND (%s::bigint IS NULL OR user_id = %s) ORDER BY date DESC;",
        (user_id, user_id),
    )
    return await cur.fetchall()


# --- Edits ----------------------------------------------------------------------------

# An edit returns the typed entry behind the row (user_id, message_id, item_no) for db/raw_bot.py, or None if
# there is no such row. message_id and item_no are None for a row that was not typed in.

async def insert_manual(
    conn: AsyncConnection,
    *,
    user_id: int,
    account_id: int,
    category_id: int | None,
    amount: Amount,
    description: str,
    comment: str | None,
    day: date,
    source_type: str,
    status: str,
    message_id: int,
    item_no: int,
) -> int:
    """Insert a typed entry and return its id."""
    cur = await conn.execute(
        """
        INSERT INTO transactions (user_id, account_id, category_id, amount, description, comment, date, source_type, status,
                                  message_id, item_no)
        VALUES (%s, %s, %s, %s, %s, %s, %s::date, %s, %s, %s, %s)
        RETURNING id;
        """,
        (user_id, account_id, category_id, amount, description, comment, day, source_type, status,
         message_id, item_no),
    )
    row = await cur.fetchone()
    return row["id"]


async def delete(conn: AsyncConnection, tx_id: int) -> dict | None:
    cur = await conn.execute(
        "DELETE FROM transactions WHERE id = %s RETURNING user_id, message_id, item_no;", (tx_id,)
    )
    return await cur.fetchone()


async def rename(conn: AsyncConnection, tx_id: int, description: str) -> dict | None:
    cur = await conn.execute(
        "UPDATE transactions SET description = %s WHERE id = %s RETURNING user_id, message_id, item_no;",
        (description, tx_id),
    )
    return await cur.fetchone()


async def set_amount(conn: AsyncConnection, tx_id: int, amount: Amount) -> dict | None:
    """Change the size of the amount. The row keeps its sign, whatever the sign of `amount`."""
    cur = await conn.execute(
        "UPDATE transactions SET amount = abs(%s) * CASE WHEN amount > 0 THEN 1 ELSE -1 END WHERE id = %s "
        "RETURNING user_id, message_id, item_no;",
        (amount, tx_id),
    )
    return await cur.fetchone()


async def set_category(conn: AsyncConnection, tx_id: int, category_id: int, amount: Amount) -> dict | None:
    """Change the automatic category (and drop a manual one), with the amount re-signed for it by the caller."""
    cur = await conn.execute(
        "UPDATE transactions SET category_id = %s, manual_category_id = NULL, amount = %s WHERE id = %s "
        "RETURNING user_id, message_id, item_no;",
        (category_id, amount, tx_id),
    )
    return await cur.fetchone()


async def fill_category(conn: AsyncConnection, ids: list[int], category_id: int) -> None:
    """Give the automatic category to those of the given rows that have none."""
    await conn.execute(
        "UPDATE transactions SET category_id = %s WHERE id = ANY(%s) AND category_id IS NULL;", (category_id, ids)
    )


async def fill_category_by_name(
    conn: AsyncConnection, name: str, category_id: int, user_id: int | None = None
) -> int:
    """
    Give the automatic category to the rows of one user, or of everyone, that have none and whose whole text
    (the description, or the description with the comment) is this name in any case. Returns their number.
    """
    cur = await conn.execute(
        """
        UPDATE transactions
        SET category_id = %s
        WHERE category_id IS NULL
          AND (%s::bigint IS NULL OR user_id = %s)
          AND upper(btrim(%s)) IN (upper(btrim(description)), upper(btrim(concat_ws(' ', description, comment))));
        """,
        (category_id, user_id, user_id, name),
    )
    return cur.rowcount


async def set_manual_category(conn: AsyncConnection, tx_id: int, category_id: int, amount: Amount) -> dict | None:
    """Set the category of this row only. It wins over the automatic one, which stays as it is."""
    cur = await conn.execute(
        "UPDATE transactions SET manual_category_id = %s, amount = %s WHERE id = %s "
        "RETURNING user_id, message_id, item_no;",
        (category_id, amount, tx_id),
    )
    return await cur.fetchone()
