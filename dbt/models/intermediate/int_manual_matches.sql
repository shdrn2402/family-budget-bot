-- A table, not a view: stg_manual is a table, and every rebuild of it would drop a view on top.
{{ config(materialized='table') }}

WITH RECURSIVE card_entries AS
(
    SELECT entry_id, entry_date, amount, account, voucher
    FROM {{ ref('stg_manual') }}
    WHERE account_type = 'card'
),

-- An entry has the full price, a purchase in instalments has one row per payment. The first payment stands for it.
card_purchases AS
(
    SELECT
        file_name,
        row_number,
        card_owner,
        purchase_date,
        CASE WHEN instalment_number = 1 THEN -original_amount ELSE amount END AS full_price
    FROM {{ ref('stg_isracard') }}
    WHERE instalment_count IS NULL
       -- Entries are in shekels.
       OR (instalment_number = 1 AND original_currency = '₪')
),

-- Every statement row an entry could belong to. A row or an entry can be here more than once.
candidates AS
(
    -- The old import already found the statement row, so nothing else is tried for these entries.
    SELECT
        1 AS step,
        'voucher' AS match_type,
        entries.entry_id,
        'isracard' AS statement,
        purchases.file_name,
        purchases.row_number,
        purchases.card_owner AS paid_with,
        purchases.purchase_date - entries.entry_date AS day_difference
    FROM card_entries AS entries
    INNER JOIN {{ ref('stg_isracard') }} AS purchases
        ON ltrim(purchases.voucher, '0') = ltrim(entries.voucher, '0')

    UNION ALL

    SELECT
        2 AS step,
        'named_card' AS match_type,
        entries.entry_id,
        'isracard' AS statement,
        purchases.file_name,
        purchases.row_number,
        purchases.card_owner AS paid_with,
        purchases.purchase_date - entries.entry_date AS day_difference
    FROM card_entries AS entries
    INNER JOIN card_purchases AS purchases
        ON purchases.card_owner = entries.account
        AND purchases.full_price = entries.amount
        AND purchases.purchase_date BETWEEN entries.entry_date - 3 AND entries.entry_date + 3
    WHERE entries.voucher IS NULL

    UNION ALL

    -- The shared card was used, but the entry names another one. Only on the same day, to avoid chance pairs.
    SELECT
        3 AS step,
        'family_card' AS match_type,
        entries.entry_id,
        'isracard' AS statement,
        purchases.file_name,
        purchases.row_number,
        purchases.card_owner AS paid_with,
        purchases.purchase_date - entries.entry_date AS day_difference
    FROM card_entries AS entries
    INNER JOIN card_purchases AS purchases
        ON purchases.card_owner = 'Family'
        AND purchases.full_price = entries.amount
        AND purchases.purchase_date = entries.entry_date
    WHERE entries.voucher IS NULL
      AND entries.account <> 'Family'

    UNION ALL

    SELECT
        4 AS step,
        'transfer' AS match_type,
        entries.entry_id,
        'leumi' AS statement,
        operations.file_name,
        operations.row_number,
        'Family' AS paid_with,
        operations.transaction_date - entries.entry_date AS day_difference
    FROM card_entries AS entries
    INNER JOIN {{ ref('stg_leumi') }} AS operations
        ON operations.operation_type = 'transfer_out'
        AND operations.amount = entries.amount
        AND operations.transaction_date BETWEEN entries.entry_date - 3 AND entries.entry_date + 3
    WHERE entries.voucher IS NULL
),

-- The best candidate comes first. Of two equally close rows the earlier one wins:
-- a purchase is usually typed in after it was made.
ranked_candidates AS
(
    SELECT
        *,
        concat_ws('/', statement, file_name, row_number) AS statement_row,
        row_number() OVER
        (
            ORDER BY step, abs(day_difference), day_difference, entry_id, file_name, row_number
        ) AS candidate_number
    FROM candidates
),

-- Goes down the list and takes the next candidate whose entry and statement row are both still free.
matches AS
(
    SELECT
        0::bigint AS candidate_number,
        ARRAY[]::text[] AS used_entries,
        ARRAY[]::text[] AS used_rows

    UNION ALL

    SELECT
        next_match.candidate_number,
        matches.used_entries || next_match.entry_id,
        matches.used_rows || next_match.statement_row
    FROM matches
    CROSS JOIN LATERAL
    (
        SELECT candidate_number, entry_id, statement_row
        FROM ranked_candidates
        WHERE ranked_candidates.candidate_number > matches.candidate_number
          AND ranked_candidates.entry_id <> ALL(matches.used_entries)
          AND ranked_candidates.statement_row <> ALL(matches.used_rows)
        ORDER BY ranked_candidates.candidate_number
        LIMIT 1
    ) AS next_match
),

last_purchases AS
(
    SELECT card_owner, max(purchase_date) AS last_purchase_date
    FROM {{ ref('stg_isracard') }}
    GROUP BY card_owner
)

SELECT
    card_entries.entry_id,
    matched.match_type,
    matched.statement,
    matched.file_name,
    matched.row_number,
    matched.paid_with,
    matched.day_difference,
    -- An entry can be paired with a purchase on its own card or on the shared one, up to 3 days later.
    -- A card without purchases has no date, so its entries wait too.
    matched.match_type IS NULL
        AND
        (
            card_entries.entry_date + 3 <= own_card.last_purchase_date
            AND card_entries.entry_date + 3 <= family_card.last_purchase_date
        ) IS NOT TRUE AS is_waiting_for_statement
FROM card_entries
LEFT JOIN
(
    SELECT ranked_candidates.*
    FROM ranked_candidates
    INNER JOIN matches USING (candidate_number)
) AS matched ON matched.entry_id = card_entries.entry_id
LEFT JOIN last_purchases AS own_card ON own_card.card_owner = card_entries.account
LEFT JOIN last_purchases AS family_card ON family_card.card_owner = 'Family'
