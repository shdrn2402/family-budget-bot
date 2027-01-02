-- The bank operations, the fees of the ATM and the cash entries must be in spending completely.
WITH expected AS
(
    SELECT 'bank' AS source, count(*) AS row_count, coalesce(sum(amount), 0) AS total
    FROM {{ ref('stg_leumi') }}
    WHERE operation_type IN ('cheque', 'interest', 'loan_payment', 'bank_fee', 'transfer_out')

    UNION ALL

    SELECT 'atm_fee' AS source, count(*) AS row_count, coalesce(sum(atm_fee), 0) AS total
    FROM {{ ref('stg_leumi') }}
    WHERE atm_fee <> 0

    UNION ALL

    SELECT 'cash' AS source, count(*) AS row_count, coalesce(sum(entries.amount), 0) AS total
    FROM {{ ref('stg_manual') }} AS entries
    WHERE entries.account_type = 'cash'
      -- Income, internal transfers and savings are not spending.
      AND NOT EXISTS
      (
          SELECT 1
          FROM {{ source('budget', 'categories') }} AS categories
          WHERE categories.id = entries.category_id
            AND (categories.parent_id = 1 OR categories.id IN (15, 41))
      )
),

found AS
(
    SELECT source, count(*) AS row_count, sum(amount) AS total
    FROM {{ ref('spending') }}
    GROUP BY source
)

SELECT
    expected.source,
    expected.row_count AS expected_count,
    coalesce(found.row_count, 0) AS spending_count,
    expected.total AS expected_total,
    coalesce(found.total, 0) AS spending_total
FROM expected
LEFT JOIN found USING (source)
WHERE expected.row_count <> coalesce(found.row_count, 0)
   OR expected.total <> coalesce(found.total, 0)
