-- A table, not a view: a view on the bot's tables would block their restore and migrations.
{{ config(materialized='table') }}

WITH paired_entries AS
(
    SELECT
        matches.statement,
        matches.file_name,
        matches.row_number,
        entries.spent_by,
        entries.item_name,
        entries.category_id
    FROM {{ ref('int_manual_matches') }} AS matches
    INNER JOIN {{ ref('stg_manual') }} AS entries USING (entry_id)
    WHERE matches.match_type IS NOT NULL
),

card_spending AS
(
    SELECT
        concat_ws('/', 'card', purchases.file_name, purchases.row_number) AS spending_id,
        purchases.transaction_date AS spending_date,
        -- The entry is paired with one payment, but the same person made the whole purchase.
        coalesce
        (
            CASE
                WHEN purchases.instalment_count IS NULL THEN entries.spent_by
                ELSE first_value(entries.spent_by) OVER
                (
                    PARTITION BY
                        purchases.card_owner,
                        purchases.merchant,
                        purchases.purchase_date,
                        purchases.original_amount,
                        purchases.instalment_count
                    ORDER BY entries.spent_by IS NULL, purchases.instalment_number, purchases.file_name, purchases.row_number
                )
            END,
            purchases.card_owner
        ) AS spent_by,
        purchases.card_owner AS paid_with,
        coalesce(categories.shop, purchases.merchant) AS item_name,
        categories.category_id,
        purchases.amount,
        categories.category_source,
        'card' AS source
    FROM {{ ref('stg_isracard') }} AS purchases
    INNER JOIN {{ ref('int_purchase_categories') }} AS categories USING (file_name, row_number)
    LEFT JOIN paired_entries AS entries
        ON entries.statement = 'isracard'
        AND entries.file_name = purchases.file_name
        AND entries.row_number = purchases.row_number
),

bank_operations AS
(
    SELECT
        operations.*,
        entries.spent_by,
        entries.item_name,
        entries.category_id AS entry_category_id,
        name_rules.category_id AS rule_category_id,
        CASE
            -- Rent is paid by cheque.
            WHEN operations.operation_type = 'cheque' THEN 21
            WHEN operations.operation_type IN ('interest', 'loan_payment') THEN 40
            WHEN operations.operation_type = 'bank_fee' THEN 42
        END AS fixed_category_id
    FROM {{ ref('stg_leumi') }} AS operations
    LEFT JOIN paired_entries AS entries
        ON entries.statement = 'leumi'
        AND entries.file_name = operations.file_name
        AND entries.row_number = operations.row_number
    LEFT JOIN {{ ref('int_name_rules') }} AS name_rules
        ON operations.operation_type = 'transfer_out'
        AND name_rules.name = upper(btrim(operations.description))
    WHERE operations.operation_type IN ('cheque', 'interest', 'loan_payment', 'bank_fee', 'transfer_out')
),

bank_spending AS
(
    SELECT
        concat_ws('/', 'bank', file_name, row_number) AS spending_id,
        transaction_date AS spending_date,
        coalesce(spent_by, 'Family') AS spent_by,
        'Family' AS paid_with,
        -- The bank does not say what a transfer was for, the entry does.
        coalesce(item_name, description) AS item_name,
        coalesce(fixed_category_id, entry_category_id, rule_category_id) AS category_id,
        amount,
        CASE
            WHEN fixed_category_id IS NOT NULL THEN 'operation_type'
            WHEN entry_category_id IS NOT NULL THEN 'typed_entry'
            WHEN rule_category_id IS NOT NULL THEN 'shop_rule'
        END AS category_source,
        'bank' AS source
    FROM bank_operations
),

-- The withdrawn cash is not spent yet, but the fee is.
atm_fees AS
(
    SELECT
        concat_ws('/', 'atm_fee', file_name, row_number) AS spending_id,
        transaction_date AS spending_date,
        'Family' AS spent_by,
        'Family' AS paid_with,
        description AS item_name,
        42 AS category_id,
        atm_fee AS amount,
        'operation_type' AS category_source,
        'atm_fee' AS source
    FROM {{ ref('stg_leumi') }}
    WHERE operation_type = 'cash_withdrawal'
      AND atm_fee <> 0
),

entry_spending AS
(
    SELECT
        concat_ws('/', CASE WHEN entries.account_type = 'cash' THEN 'cash' ELSE 'waiting_entry' END, entries.entry_id) AS spending_id,
        entries.entry_date AS spending_date,
        entries.spent_by,
        CASE WHEN entries.account_type = 'cash' THEN 'Cash' ELSE entries.account END AS paid_with,
        entries.item_name,
        entries.category_id,
        entries.amount,
        entries.category_source,
        CASE WHEN entries.account_type = 'cash' THEN 'cash' ELSE 'waiting_entry' END AS source
    FROM {{ ref('stg_manual') }} AS entries
    LEFT JOIN {{ ref('int_manual_matches') }} AS matches USING (entry_id)
    LEFT JOIN {{ source('budget', 'categories') }} AS categories ON categories.id = entries.category_id
    WHERE (entries.account_type = 'cash' OR (entries.account_type = 'card' AND matches.is_waiting_for_statement))
      -- Not spending: income, 15 is "Internal Transfer", 41 is "Savings & Investments".
      AND categories.parent_id IS DISTINCT FROM 1
      AND (entries.category_id IS NULL OR entries.category_id NOT IN (15, 41))
),

all_spending AS
(
    SELECT * FROM card_spending
    UNION ALL
    SELECT * FROM bank_spending
    UNION ALL
    SELECT * FROM atm_fees
    UNION ALL
    SELECT * FROM entry_spending
)

SELECT
    all_spending.spending_id,
    all_spending.spending_date,
    all_spending.spent_by,
    all_spending.paid_with,
    all_spending.item_name,
    all_spending.category_id,
    coalesce(categories.name->>'ru', 'Без категории') AS category,
    coalesce(parents.name->>'ru', categories.name->>'ru', 'Без категории') AS parent_category,
    all_spending.amount,
    all_spending.category_source,
    all_spending.source
FROM all_spending
LEFT JOIN {{ source('budget', 'categories') }} AS categories ON categories.id = all_spending.category_id
LEFT JOIN {{ source('budget', 'categories') }} AS parents ON parents.id = categories.parent_id
