SELECT file_name, row_number
FROM {{ ref('stg_bit') }}
GROUP BY file_name, row_number
HAVING count(*) > 1
