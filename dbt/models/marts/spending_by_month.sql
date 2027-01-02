-- A table, not a view: spending is a table, and every rebuild of it would drop a view on top.
{{ config(materialized='table') }}

SELECT
    date_trunc('month', spending_date)::date AS month,
    parent_category,
    category,
    category_id,
    sum(amount) AS amount,
    count(*) AS spending_count
FROM {{ ref('spending') }}
GROUP BY date_trunc('month', spending_date)::date, parent_category, category, category_id
