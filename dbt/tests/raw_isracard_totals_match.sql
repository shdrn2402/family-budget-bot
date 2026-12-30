-- Statements whose rows do not add up to the total in their title.
-- A warning, not an error: the bank may charge a few purchases together with a statement
-- while Isracard lists them only in the next one. The title then includes them and the rows
-- do not. Such a statement differs for good; nothing is lost, as the rows come with the next one.
{{ config(severity='warn') }}

SELECT
    file_name,
    statement_total,
    coalesce(sum(charge_amount) FILTER (WHERE section = 'billing'), 0) AS rows_total
FROM {{ source('raw', 'raw_isracard') }}
WHERE statement_total IS NOT NULL
  AND statement_billing_date >= '{{ var("start_date") }}'::date
GROUP BY file_name, statement_total
HAVING coalesce(sum(charge_amount) FILTER (WHERE section = 'billing'), 0) != statement_total
