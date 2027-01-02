-- A table, not a view: every rebuild of the tables below would drop a view on top.
{{ config(materialized='table') }}

WITH card_purchases AS
(
    SELECT
        concat_ws('/', 'card', purchases.file_name, purchases.row_number) AS spending_id,
        categories.bit_recipient,
        -- All Bit payments have the same text, so without a recipient a rule would catch every one of them.
        CASE
            WHEN categories.bit_recipient IS NOT NULL THEN categories.bit_recipient
            WHEN purchases.merchant !~* 'BIT\M' THEN coalesce(categories.shop, purchases.merchant)
        END AS rule_name,
        nullif(ltrim(purchases.voucher, '0'), '') AS voucher,
        -- Every payment of a purchase in instalments has its own voucher, and a category for one is for all.
        CASE
            WHEN purchases.instalment_count IS NULL THEN ARRAY[nullif(ltrim(purchases.voucher, '0'), '')]
            ELSE array_agg(nullif(ltrim(purchases.voucher, '0'), '')) OVER
            (
                PARTITION BY
                    purchases.card_owner,
                    purchases.merchant,
                    purchases.purchase_date,
                    purchases.original_amount,
                    purchases.instalment_count
            )
        END AS purchase_vouchers
    FROM {{ ref('stg_isracard') }} AS purchases
    INNER JOIN {{ ref('int_purchase_categories') }} AS categories USING (file_name, row_number)
),

bank_operations AS
(
    SELECT
        concat_ws('/', 'bank', file_name, row_number) AS spending_id,
        description AS rule_name
    FROM {{ ref('stg_leumi') }}
),

typed_entries AS
(
    SELECT
        concat_ws('/', CASE WHEN account_type = 'cash' THEN 'cash' ELSE 'waiting_entry' END, entry_id) AS spending_id,
        item_name AS rule_name,
        transaction_id,
        user_id,
        message_id,
        item_no
    FROM {{ ref('stg_manual') }}
)

SELECT
    spending.spending_id,
    spending.spending_date,
    spending.amount,
    spending.source,
    -- The card statement does not say who got a Bit payment, and the marts leave it out.
    coalesce(card_purchases.bit_recipient, spending.item_name) AS item_name,
    upper(btrim(coalesce(card_purchases.rule_name, bank_operations.rule_name, typed_entries.rule_name))) AS rule_name,
    card_purchases.voucher,
    card_purchases.purchase_vouchers,
    typed_entries.transaction_id,
    typed_entries.user_id,
    typed_entries.message_id,
    typed_entries.item_no
FROM {{ ref('spending') }} AS spending
LEFT JOIN card_purchases USING (spending_id)
LEFT JOIN bank_operations USING (spending_id)
LEFT JOIN typed_entries USING (spending_id)
WHERE spending.category_id IS NULL
