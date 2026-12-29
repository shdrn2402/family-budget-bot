WITH statement_rows AS
(
    SELECT
        *,
        -- "Payment N of M" in the notes of a purchase paid in instalments.
        regexp_match(notes, 'תשלום (\d+) מתוך (\d+)') AS instalment
    FROM {{ source('raw', 'raw_isracard') }}
    -- A row that is not charged yet has no charge amount. It comes charged in a later statement.
    WHERE charge_amount IS NOT NULL
      -- Partial charges of a purchase. The purchase has its own row, in the table
      -- "עסקאות לידיעה" (section unknown), so with these rows it would count twice.
      AND NOT (purchase_date IS NULL AND merchant LIKE 'חיוב חודשי%')
),

dated_rows AS
(
    SELECT
        *,
        -- Every instalment has the date of the whole purchase, so it counts when it is charged.
        CASE WHEN instalment IS NULL THEN purchase_date ELSE statement_billing_date END AS transaction_date
    FROM statement_rows
)

SELECT
    file_name,
    row_number,
    section,
    card_owner,
    transaction_date,
    purchase_date,
    merchant,
    -charge_amount AS amount,
    amount AS original_amount,
    currency AS original_currency,
    instalment[1]::integer AS instalment_number,
    instalment[2]::integer AS instalment_count,
    voucher,
    notes
FROM dated_rows
WHERE transaction_date >= '{{ var("start_date") }}'::date
