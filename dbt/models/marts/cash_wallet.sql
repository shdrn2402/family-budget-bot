-- A table, not a view: int_cash_movements is a table, and every rebuild of it would drop a view on top.
{{ config(materialized='table') }}

WITH months AS
(
    SELECT generate_series
    (
        date_trunc('month', '{{ var("start_date") }}'::date),
        (SELECT max(movement_date) FROM {{ ref('int_cash_movements') }}),
        interval '1 month'
    )::date AS month
),

monthly_totals AS
(
    SELECT
        months.month,
        coalesce(sum(movements.amount) FILTER (WHERE movements.movement_type = 'withdrawal'), 0) AS withdrawn,
        coalesce(sum(movements.amount) FILTER (WHERE movements.movement_type = 'deposit'), 0) AS deposited,
        coalesce(sum(movements.amount) FILTER (WHERE movements.movement_type = 'spending'), 0) AS spent,
        coalesce(sum(movements.amount) FILTER (WHERE movements.movement_type = 'unaccounted'), 0) AS unaccounted,
        coalesce(sum(movements.amount), 0) AS total
    FROM months
    LEFT JOIN {{ ref('int_cash_movements') }} AS movements
        ON date_trunc('month', movements.movement_date)::date = months.month
    GROUP BY months.month
)

SELECT
    month,
    withdrawn,
    deposited,
    spent,
    unaccounted,
    -- The wallet starts empty: nobody knows how much cash was at home on start_date.
    sum(total) OVER (ORDER BY month) AS balance
FROM monthly_totals
