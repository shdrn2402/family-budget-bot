-- Charged rows that stg_isracard would drop because they have no date to count on.
SELECT file_name, row_number
FROM {{ source('raw', 'raw_isracard') }}
WHERE charge_amount IS NOT NULL
  AND
  (
      (purchase_date IS NULL AND merchant NOT LIKE 'חיוב חודשי%')
      OR (notes ~ 'תשלום \d+ מתוך \d+' AND statement_billing_date IS NULL)
  )
