-- Months in which the account paid another sum for a card than its Isracard statements charge.
-- A warning, not an error: the statements of the account and of the cards are uploaded
-- separately, so one of them may not be there yet.
{{ config(severity='warn') }}

WITH account_charges AS
(
    SELECT
        split_part(description, ' - ', 2) AS card_owner,
        date_trunc('month', transaction_date)::date AS charge_month,
        -sum(amount) AS account_total
    FROM {{ ref('stg_leumi') }}
    WHERE operation_type = 'card_charge'
    GROUP BY 1, 2
),

isracard_rows AS
(
    SELECT
        card_owner,
        charge_amount,
        coalesce(bank_charge_date, statement_billing_date, purchase_date) AS charge_date
    FROM {{ source('raw', 'raw_isracard') }}
    -- The section unknown only informs about a purchase; its partial charges are in billing.
    WHERE section IN ('billing', 'outside_billing')
),

card_charges AS
(
    SELECT
        card_owner,
        date_trunc('month', charge_date)::date AS charge_month,
        sum(charge_amount) AS card_total
    FROM isracard_rows
    WHERE charge_date >= '{{ var("start_date") }}'::date
      AND charge_date <= (SELECT max(transaction_date) FROM {{ ref('stg_leumi') }})
    GROUP BY 1, 2
)

SELECT card_owner, charge_month, account_total, card_total
FROM account_charges
FULL JOIN card_charges USING (card_owner, charge_month)
WHERE coalesce(account_total, 0) != coalesce(card_total, 0)
