"""The ledger (`transactions`): manual entries, statement imports and edits."""
from datetime import date
from decimal import Decimal

from psycopg import AsyncConnection, AsyncCursor

from db import accounts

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


async def latest_date(conn: AsyncConnection, source_type: str) -> date | None:
    """The newest row date from one source (e.g. 'import_bit'), or None."""
    cur = await conn.execute("SELECT MAX(date) AS max FROM transactions WHERE source_type = %s;", (source_type,))
    row = await cur.fetchone()
    return row["max"] if row else None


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


# --- Statement import -------------------------------------------------------------------

async def _append_to_comment(cur: AsyncCursor, transaction_id: int, text: str | None) -> bool:
    """
    Append `text` to a transaction's comment unless it's already there.
    Compares literally (position(), not LIKE), so '%' and '_' in names are ordinary characters.
    Returns True if the comment changed.
    """
    text = (text or "").strip()
    if not text:
        return False
    await cur.execute(
        """
        UPDATE transactions
        SET comment = CASE WHEN comment IS NULL OR comment = '' THEN %s ELSE comment || ', ' || %s END
        WHERE id = %s AND (comment IS NULL OR position(%s IN comment) = 0);
        """,
        (text, text, transaction_id, text),
    )
    return cur.rowcount > 0


async def save_statement_rows(conn: AsyncConnection, user_id: int, rows: list[dict]) -> int:
    """
    Save imported statement rows, reconciling them with existing rows.

    A row matches an existing one on the same account, with the same amount, within ±3 days,
    that is either pending or comes from the other import source (Bit <-> card/bank statement).
    Exception: a pending entry on a transit account ("paid with Bit") may be confirmed by a Bit
    row on any account, and moves to that account. Among several candidates, a same-account row
    comes first, then the closest date, then the oldest row (#17). Then:
    - existing row is pending (manual entry): it's confirmed with the imported details;
    - importing Bit, existing card/bank row: the counterparty is appended to its comment, and the
      Bit line's id is kept in merged_external_id;
    - importing card/bank, existing Bit row: its external_id and source are taken over, and the
      old Bit id moves to merged_external_id.
    A row that already took a merge (merged_external_id set) is no longer a candidate (#60).
    Rows whose id is already stored (as external_id or merged_external_id) are skipped as
    duplicates before any matching.
    Rows without a match are inserted, owned by the account's owner (else by `user_id`).

    Returns the number of new or merged rows. The batch is atomic: on a database error nothing
    is saved and the error is raised. On a connection with no open transaction it commits.
    """
    inserted_count = 0
    async with conn.transaction():
        account_owners = await accounts.owners(conn)

        async with conn.cursor() as cur:
            for tx in rows:
                # Already stored (e.g. a statement uploaded again): a duplicate. This must come before
                # matching, which could otherwise try to give another row this same external_id (#15).
                if tx.get('external_id'):
                    await cur.execute(
                        "SELECT 1 FROM transactions WHERE external_id = %s OR merged_external_id = %s;",
                        (tx['external_id'], tx['external_id']),
                    )
                    if await cur.fetchone():
                        continue

                current_source = tx.get('source_type', 'import_xls')
                target_sources = ['import_xls'] if current_source == 'import_bit' else ['import_bit']

                # Find a pending manual entry or a row from the other import source on the same
                # account, or a pending "paid with Bit" entry on transit for an incoming Bit row.
                await cur.execute(
                    """
                    SELECT id, source_type, status FROM transactions
                    WHERE amount = %s
                      AND (status = 'pending' OR source_type = ANY(%s))
                      AND merged_external_id IS NULL
                      AND date BETWEEN %s::date - INTERVAL '3 days' AND %s::date + INTERVAL '3 days'
                      AND (account_id = %s
                           OR (%s AND status = 'pending'
                               AND account_id IN (SELECT id FROM accounts WHERE type = 'transit')))
                    ORDER BY account_id <> %s, abs(date::date - %s::date), id
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED;
                    """,
                    (tx['amount'], target_sources, tx['date'], tx['date'],
                     tx['account_id'], current_source == 'import_bit', tx['account_id'], tx['date'])
                )
                match = await cur.fetchone()

                if match is None:
                    tx_user_id = account_owners.get(tx['account_id'])
                    if tx_user_id is None:
                        tx_user_id = user_id

                    await cur.execute(
                        """
                        INSERT INTO transactions (user_id, account_id, category_id, amount, description, comment, date, external_id, source_type, status)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'confirmed')
                        ON CONFLICT (external_id) DO NOTHING;
                        """,
                        (
                            tx_user_id,
                            tx['account_id'],
                            tx.get('category_id'),
                            tx['amount'],
                            tx['description'],
                            tx.get('comment'),
                            tx['date'],
                            tx['external_id'],
                            current_source,
                        )
                    )
                    if cur.rowcount > 0:
                        inserted_count += 1

                elif match['status'] == 'pending':
                    # A manual entry waiting for a statement (card/bank or Bit): confirm it with the
                    # imported details. Its own text moves to the comment, followed by the imported
                    # comment (e.g. the Bit counterparty).
                    await cur.execute(
                        """
                        UPDATE transactions
                        SET status = 'confirmed',
                            external_id = %s,
                            date = %s,
                            source_type = %s,
                            account_id = %s,
                            comment = concat_ws(', ', description, NULLIF(comment, ''), NULLIF(%s, '')),
                            description = %s
                        WHERE id = %s;
                        """,
                        (tx['external_id'], tx['date'], current_source, tx['account_id'],
                         tx.get('comment'), tx['description'], match['id'])
                    )
                    inserted_count += 1

                elif current_source == 'import_bit':
                    # Bit row matching a card/bank row: keep the statement's external_id and only add
                    # the counterparty. If it's already there, it's a re-import over a row merged
                    # before merged_external_id existed: a duplicate, and the id is filled in now.
                    if await _append_to_comment(cur, match['id'], tx.get('comment')):
                        inserted_count += 1
                    await cur.execute(
                        "UPDATE transactions SET merged_external_id = %s WHERE id = %s;",
                        (tx['external_id'], match['id']),
                    )

                else:
                    # Card/bank row matching a Bit row: the statement is the source of truth, so take
                    # over external_id and source, and add the statement text to the comment.
                    description = (tx.get('description') or "").strip()
                    await cur.execute(
                        """
                        UPDATE transactions
                        SET merged_external_id = external_id,
                            external_id = %s,
                            source_type = 'import_xls',
                            comment = CASE
                                          WHEN comment IS NULL OR comment = '' THEN %s
                                          WHEN position(%s IN comment) > 0 THEN comment
                                          ELSE comment || ', ' || %s
                                      END
                        WHERE id = %s;
                        """,
                        (tx['external_id'], description, description, description, match['id'])
                    )
                    inserted_count += 1

    return inserted_count
