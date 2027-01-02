-- Payments of one purchase with different categories, or some with a category and some without.
SELECT
    purchases.card_owner,
    purchases.merchant,
    purchases.purchase_date,
    purchases.original_amount,
    purchases.instalment_count
FROM {{ ref('stg_isracard') }} AS purchases
INNER JOIN {{ ref('int_purchase_categories') }} AS categories USING (file_name, row_number)
WHERE purchases.instalment_count IS NOT NULL
GROUP BY
    purchases.card_owner,
    purchases.merchant,
    purchases.purchase_date,
    purchases.original_amount,
    purchases.instalment_count
-- 0 stands for no category.
HAVING count(DISTINCT coalesce(categories.category_id, 0)) > 1
