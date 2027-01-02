-- The bot finds a card purchase by its voucher, and a typed entry by its message or its row in the ledger.
-- Without them the choice "this purchase only" is lost. Only a Bit payment can have no name for a rule.
SELECT
    uncategorized.spending_id,
    uncategorized.source,
    uncategorized.rule_name
FROM {{ ref('int_uncategorized') }} AS uncategorized
LEFT JOIN {{ ref('stg_isracard') }} AS purchases
    ON uncategorized.spending_id = concat_ws('/', 'card', purchases.file_name, purchases.row_number)
WHERE (uncategorized.source = 'card' AND uncategorized.voucher IS NULL)
   OR (uncategorized.source IN ('cash', 'waiting_entry') AND uncategorized.transaction_id IS NULL AND uncategorized.message_id IS NULL)
   OR (uncategorized.rule_name IS NULL AND (purchases.merchant ~* 'BIT\M') IS NOT TRUE)
