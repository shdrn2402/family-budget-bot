SELECT month, category_id
FROM {{ ref('spending_by_month') }}
GROUP BY month, category_id
HAVING count(*) > 1
