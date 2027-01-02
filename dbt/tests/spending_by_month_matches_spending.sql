-- Every month must have the same sum and the same number of expenses in both tables.
WITH expenses AS
(
    SELECT date_trunc('month', spending_date)::date AS month, count(*) AS row_count, sum(amount) AS total
    FROM {{ ref('spending') }}
    GROUP BY 1
),

months AS
(
    SELECT month, sum(spending_count) AS row_count, sum(amount) AS total
    FROM {{ ref('spending_by_month') }}
    GROUP BY month
)

SELECT
    month,
    expenses.row_count AS spending_count,
    months.row_count AS month_count,
    expenses.total AS spending_total,
    months.total AS month_total
FROM expenses
FULL JOIN months USING (month)
WHERE expenses.row_count IS DISTINCT FROM months.row_count
   OR expenses.total IS DISTINCT FROM months.total
