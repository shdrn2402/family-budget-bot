"""Spending without a category, from the dbt table `intermediate.int_uncategorized`, and the choice for one purchase.

dbt rebuilds its table at night and after a loaded statement, so rows that got a category since then are left out here.
"""
from psycopg import AsyncConnection

_OPEN_ROWS = """
    SELECT
        -- Short enough for a button. Another purchase under the same spending_id has another key.
        left(md5(concat_ws('|', listed.spending_id, listed.spending_date, listed.amount, listed.rule_name)), 12) AS key,
        listed.spending_id,
        listed.spending_date,
        listed.amount,
        listed.item_name,
        listed.rule_name,
        listed.voucher,
        ledger.id AS ledger_id
    FROM intermediate.int_uncategorized AS listed
    LEFT JOIN LATERAL
    (
        SELECT id, coalesce(manual_category_id, category_id) AS category_id
        FROM budget.transactions
        WHERE id = listed.transaction_id
           OR (user_id, message_id, item_no) = (listed.user_id, listed.message_id, listed.item_no)
        LIMIT 1
    ) AS ledger ON TRUE
    WHERE CASE
        -- An entry older than raw.raw_bot has its category in the ledger only, no rule gives it one in dbt.
        WHEN listed.transaction_id IS NOT NULL THEN ledger.id IS NOT NULL AND ledger.category_id IS NULL
        ELSE NOT EXISTS
        (
            SELECT FROM app.merchant_rules
            WHERE pattern = listed.rule_name
              AND match_type IN ('exact', 'legacy')
              AND min_abs_amount IS NULL
              AND max_abs_amount IS NULL
        )
        AND NOT EXISTS
        (
            SELECT FROM app.purchase_categories WHERE voucher = ANY(listed.purchase_vouchers)
        )
        AND NOT EXISTS
        (
            SELECT FROM raw.raw_bot_actions AS actions
            WHERE (actions.user_id, actions.message_id, actions.item_no)
                  = (listed.user_id, listed.message_id, listed.item_no)
              AND actions.action IN ('set_category', 'set_category_shop', 'delete')
        )
    END
"""


async def is_ready(conn: AsyncConnection) -> bool:
    """False until dbt has built the table for the first time."""
    cur = await conn.execute("SELECT to_regclass('intermediate.int_uncategorized') IS NOT NULL AS ready;")
    row = await cur.fetchone()
    return bool(row and row["ready"])


async def list_open(conn: AsyncConnection) -> list[dict]:
    """Everyone's rows that still have no category, newest first (key, spending_date, amount, item_name, rule_name
    or None if no rule may be made, voucher of a card purchase, ledger_id of a typed entry)."""
    cur = await conn.execute(f"SELECT * FROM ({_OPEN_ROWS}) AS open_rows ORDER BY spending_date DESC, spending_id;")
    return await cur.fetchall()


async def get_open(conn: AsyncConnection, key: str) -> dict | None:
    """One of these rows, or None if it has a category by now or is not in the table any more."""
    cur = await conn.execute(f"SELECT * FROM ({_OPEN_ROWS}) AS open_rows WHERE key = %s LIMIT 1;", (key,))
    return await cur.fetchone()


async def set_purchase_category(conn: AsyncConnection, voucher: str, category_id: int) -> None:
    """Set the category of one card purchase. dbt puts it before every rule."""
    await conn.execute(
        """
        INSERT INTO app.purchase_categories (voucher, category_id)
        VALUES (%s, %s)
        ON CONFLICT (voucher) DO UPDATE SET category_id = EXCLUDED.category_id, updated_at = now();
        """,
        (voucher, category_id),
    )


async def clear_purchase_category(conn: AsyncConnection, voucher: str) -> None:
    """Forget the category of one card purchase, so that the rules decide again."""
    await conn.execute("DELETE FROM app.purchase_categories WHERE voucher = %s;", (voucher,))
