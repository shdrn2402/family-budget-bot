"""Merchant rules (`app.merchant_rules`) and name normalization (`app.merchant_names`)."""
from psycopg import AsyncConnection

from budget_core.categorize import MerchantName, MerchantRule
from db import transactions

_RULE_ORDER = "ORDER BY priority, id"


async def get_rules(conn: AsyncConnection) -> list[MerchantRule]:
    """Every rule, in the order the categorizer tries them (priority, then the older rule; #65)."""
    cur = await conn.execute(
        "SELECT pattern, category_id, match_type, min_abs_amount, max_abs_amount "
        f"FROM app.merchant_rules {_RULE_ORDER};"
    )
    return [MerchantRule(r["pattern"], r["category_id"], r["match_type"], r["min_abs_amount"], r["max_abs_amount"])
            for r in await cur.fetchall()]


async def get_names(conn: AsyncConnection) -> list[MerchantName]:
    """Name normalization from app.merchant_names, in the order it's tried."""
    cur = await conn.execute(f"SELECT pattern, canonical_name FROM app.merchant_names {_RULE_ORDER};")
    return [MerchantName(r["pattern"], r["canonical_name"]) for r in await cur.fetchall()]


async def find_category(conn: AsyncConnection, item_name: str, comment: str | None = None) -> int | None:
    """The category of a typed entry by its rule, in any case, or None.

    A rule for the name with the comment goes before a rule for the name alone, as in stg_manual in dbt.
    Typed entries have no amount to compare, so rules with an amount band don't apply.
    """
    cur = await conn.execute(
        """
        SELECT category_id
        FROM app.merchant_rules
        CROSS JOIN (SELECT upper(btrim(concat_ws(' ', %s::text, %s::text))) AS full_name, upper(btrim(%s)) AS name) AS typed
        WHERE pattern IN (typed.full_name, typed.name) AND match_type IN ('exact', 'legacy')
          AND min_abs_amount IS NULL AND max_abs_amount IS NULL
        ORDER BY pattern = typed.full_name DESC, priority, id
        LIMIT 1;
        """,
        (item_name, comment, item_name),
    )
    row = await cur.fetchone()
    return row["category_id"] if row else None


async def set_shop_category(conn: AsyncConnection, name: str, category_id: int) -> None:
    """Give a shop's cleaned statement name this category: change its rule, or add an exact one."""
    await conn.execute(
        """
        INSERT INTO app.merchant_rules (pattern, category_id, match_type)
        VALUES (upper(btrim(%s)), %s, 'exact')
        ON CONFLICT (pattern, min_abs_amount, max_abs_amount)
        DO UPDATE SET category_id = EXCLUDED.category_id, updated_at = now();
        """,
        (name, category_id),
    )


async def learn(conn: AsyncConnection, alias_name: str, category_id: int, user_id: int) -> int:
    """
    Remember alias_name -> category_id (overwriting an existing rule, #37), then give that
    category to the user's uncategorized rows with exactly this text.
    Returns the number of rows categorized.
    """
    await conn.execute(
        """
        INSERT INTO app.merchant_rules (pattern, category_id)
        VALUES (upper(btrim(%s)), %s)
        ON CONFLICT (pattern, min_abs_amount, max_abs_amount)
        DO UPDATE SET category_id = EXCLUDED.category_id, updated_at = now();
        """,
        (alias_name, category_id),
    )
    return await transactions.fill_category_by_name(conn, alias_name, category_id, user_id)
