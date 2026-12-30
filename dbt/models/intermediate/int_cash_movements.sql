-- A table, not a view: stg_manual is a table, and every rebuild of it would drop a view on top.
{{ config(materialized='table') }}

SELECT
    transaction_date AS movement_date,
    CASE WHEN operation_type = 'cash_withdrawal' THEN 'withdrawal' ELSE 'deposit' END AS movement_type,
    -- What leaves the account comes into the wallet. The fee of the ATM stays with the bank.
    -(amount - coalesce(atm_fee, 0)) AS amount,
    NULL::text AS spent_by,
    NULL::text AS item_name,
    NULL::integer AS category_id,
    NULL::text AS entry_id
FROM {{ ref('stg_leumi') }}
WHERE operation_type IN ('cash_withdrawal', 'cash_deposit')

UNION ALL

SELECT
    entry_date AS movement_date,
    -- 44 is the category "Unaccounted Expenses".
    CASE WHEN category_id = 44 THEN 'unaccounted' ELSE 'spending' END AS movement_type,
    amount,
    spent_by,
    item_name,
    category_id,
    entry_id
FROM {{ ref('stg_manual') }}
WHERE account_type = 'cash'
