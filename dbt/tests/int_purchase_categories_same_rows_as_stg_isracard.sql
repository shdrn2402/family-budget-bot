-- Every purchase must be there exactly once. If not, a purchase is lost or counted twice on the way,
-- or the table is older than the statements and needs a dbt run.
WITH all_rows AS
(
    SELECT file_name, row_number, 1 AS purchases, 0 AS categories
    FROM {{ ref('stg_isracard') }}

    UNION ALL

    SELECT file_name, row_number, 0 AS purchases, 1 AS categories
    FROM {{ ref('int_purchase_categories') }}
)

SELECT
    file_name,
    row_number,
    sum(purchases) AS purchases,
    sum(categories) AS categories
FROM all_rows
GROUP BY file_name, row_number
HAVING sum(purchases) <> 1 OR sum(categories) <> 1
