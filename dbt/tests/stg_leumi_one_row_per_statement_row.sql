SELECT file_name, row_number
FROM {{ ref('stg_leumi') }}
GROUP BY file_name, row_number
HAVING count(*) > 1
