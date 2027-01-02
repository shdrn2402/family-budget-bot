-- Statements whose rows do not add up to the total in their title.
-- If the billing day is not a business day, the bank takes the total on a later day. Isracard then adds
-- to the title the purchases charged separately to the same card on that day, but lists them only in the
-- next statement, in the section outside_billing. So they are added to the billing rows here.
-- A warning, not an error: until the account statement and the next Isracard statement are loaded,
-- such a statement still differs.
{{ config(severity='warn') }}

WITH statements AS
(
    SELECT
        file_name,
        card_owner,
        statement_billing_date,
        statement_total,
        coalesce(sum(charge_amount) FILTER (WHERE section = 'billing'), 0) AS billing_total
    FROM {{ source('raw', 'raw_isracard') }}
    WHERE statement_total IS NOT NULL
      AND statement_billing_date >= '{{ var("start_date") }}'::date
    GROUP BY file_name, card_owner, statement_billing_date, statement_total
),

charged_statements AS
(
    SELECT
        *,
        -- The day the account paid the total. Empty if the account statement is not loaded yet.
        (
            SELECT min(operations.transaction_date)
            FROM {{ ref('stg_leumi') }} AS operations
            WHERE operations.operation_type = 'card_charge'
              AND operations.description = 'ISRACARD - ' || statements.card_owner
              AND operations.amount = -statements.statement_total
              AND operations.transaction_date BETWEEN statements.statement_billing_date
                                                  AND statements.statement_billing_date + 7
        ) AS bank_charge_date
    FROM statements
),

totals AS
(
    SELECT
        *,
        (
            SELECT coalesce(sum(purchases.charge_amount), 0)
            FROM {{ source('raw', 'raw_isracard') }} AS purchases
            WHERE purchases.section = 'outside_billing'
              AND purchases.card_owner = charged_statements.card_owner
              AND purchases.bank_charge_date = charged_statements.bank_charge_date
        ) AS same_day_total
    FROM charged_statements
)

SELECT file_name, statement_total, billing_total, same_day_total
FROM totals
WHERE billing_total + same_day_total != statement_total
