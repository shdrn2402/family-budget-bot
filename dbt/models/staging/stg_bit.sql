SELECT
    file_name,
    row_number,
    date AS payment_date,
    direction,
    counterparty AS recipient,
    amount,
    payment_method,
    description
FROM {{ source('raw', 'raw_bit') }}
-- The older export says Done, the newer one Completed. Other payments did not go through.
WHERE status IN ('Done', 'Completed')
  AND date >= '{{ var("start_date") }}'::date
