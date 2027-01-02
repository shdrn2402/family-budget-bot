-- The bot finds a card purchase by its voucher, and a typed entry by its message or its row in the ledger.
-- Without them the choice "this purchase only" is lost.
SELECT
    spending_id,
    source
FROM {{ ref('int_uncategorized') }}
WHERE (source = 'card' AND voucher IS NULL)
   OR (source IN ('cash', 'waiting_entry') AND transaction_id IS NULL AND message_id IS NULL)
