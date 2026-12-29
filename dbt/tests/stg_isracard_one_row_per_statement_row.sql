SELECT file_name, row_number
FROM {{ ref('stg_isracard') }}
GROUP BY file_name, row_number
HAVING count(*) > 1
