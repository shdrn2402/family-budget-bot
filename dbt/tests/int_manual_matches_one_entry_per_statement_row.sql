SELECT statement, file_name, row_number
FROM {{ ref('int_manual_matches') }}
WHERE match_type IS NOT NULL
GROUP BY statement, file_name, row_number
HAVING count(*) > 1
