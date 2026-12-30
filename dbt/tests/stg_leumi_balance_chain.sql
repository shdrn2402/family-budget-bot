-- The opening balance of a statement plus its rows in stg_leumi must give the opening balance
-- of the next statement, and for the last statement its last printed balance. If not, there is
-- a gap between the statements, or an operation is lost or counted twice.
WITH statements AS
(
    SELECT
        file_name,
        -- A statement that begins before start_date has only a part of its rows in stg_leumi,
        -- so it is counted from the last balance before that date.
        CASE
            WHEN min(date) < '{{ var("start_date") }}'::date
            THEN (array_agg(balance ORDER BY row_number DESC)
                  FILTER (WHERE balance IS NOT NULL AND date < '{{ var("start_date") }}'::date))[1]
            ELSE max(statement_opening_balance)
        END AS start_balance,
        max(statement_opening_balance) AS opening_balance,
        (array_agg(balance ORDER BY row_number DESC) FILTER (WHERE balance IS NOT NULL))[1] AS last_balance
    FROM {{ source('raw', 'raw_leumi') }}
    GROUP BY file_name
    HAVING max(date) >= '{{ var("start_date") }}'::date
),

model_totals AS
(
    SELECT file_name, sum(amount) AS total
    FROM {{ ref('stg_leumi') }}
    GROUP BY file_name
),

chain AS
(
    SELECT
        file_name,
        start_balance + coalesce(total, 0) AS calculated_balance,
        CASE
            WHEN lead(file_name) OVER (ORDER BY file_name) IS NULL THEN last_balance
            ELSE lead(opening_balance) OVER (ORDER BY file_name)
        END AS expected_balance
    FROM statements
    LEFT JOIN model_totals USING (file_name)
)

SELECT file_name, calculated_balance, expected_balance
FROM chain
WHERE calculated_balance IS NULL
   OR expected_balance IS NULL
   OR calculated_balance != expected_balance
