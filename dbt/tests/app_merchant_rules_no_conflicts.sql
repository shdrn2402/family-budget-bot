-- Rules for the same name, apart from upper and lower case, that give different categories.
-- Only the first one by priority and id works. Rules with other limits for the amount are no conflict.
-- A warning, not an error: somebody has to decide which category is right.
{{ config(severity='warn') }}

SELECT
    upper(btrim(pattern)) AS name,
    min_abs_amount,
    max_abs_amount,
    array_agg(category_id ORDER BY priority, id) AS category_ids
FROM {{ source('app', 'merchant_rules') }}
WHERE match_type IN ('exact', 'legacy')
GROUP BY upper(btrim(pattern)), min_abs_amount, max_abs_amount
HAVING count(DISTINCT category_id) > 1
