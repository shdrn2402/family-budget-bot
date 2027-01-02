-- Every purchase of the statements must be in spending once, with its amount and in its month.
WITH purchases AS
(
    SELECT date_trunc('month', transaction_date)::date AS month, count(*) AS row_count, sum(amount) AS total
    FROM {{ ref('stg_isracard') }}
    GROUP BY 1
),

card_spending AS
(
    SELECT date_trunc('month', spending_date)::date AS month, count(*) AS row_count, sum(amount) AS total
    FROM {{ ref('spending') }}
    WHERE source = 'card'
    GROUP BY 1
)

SELECT
    month,
    purchases.row_count AS purchases_count,
    card_spending.row_count AS spending_count,
    purchases.total AS purchases_total,
    card_spending.total AS spending_total
FROM purchases
FULL JOIN card_spending USING (month)
WHERE purchases.row_count IS DISTINCT FROM card_spending.row_count
   OR purchases.total IS DISTINCT FROM card_spending.total
