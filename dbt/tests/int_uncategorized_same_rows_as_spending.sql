-- Every expense without a category must be there exactly once, and nothing else.
WITH all_rows AS
(
    SELECT spending_id, amount, 1 AS expenses, 0 AS uncategorized
    FROM {{ ref('spending') }}
    WHERE category_id IS NULL

    UNION ALL

    SELECT spending_id, amount, 0 AS expenses, 1 AS uncategorized
    FROM {{ ref('int_uncategorized') }}
)

SELECT
    spending_id,
    amount,
    sum(expenses) AS expenses,
    sum(uncategorized) AS uncategorized
FROM all_rows
GROUP BY spending_id, amount
HAVING sum(expenses) <> 1 OR sum(uncategorized) <> 1
