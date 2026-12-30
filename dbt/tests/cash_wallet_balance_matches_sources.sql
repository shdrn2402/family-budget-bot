-- The last balance of the wallet must be everything that came from the bank account and the manual entries.
-- If not, a movement is lost or counted twice on the way, or the tables are older than the statements
-- and need a dbt run.
WITH totals AS
(
    SELECT
        (SELECT balance FROM {{ ref('cash_wallet') }} ORDER BY month DESC LIMIT 1) AS wallet_balance,
        (
            SELECT coalesce(-sum(amount - coalesce(atm_fee, 0)), 0)
            FROM {{ ref('stg_leumi') }}
            WHERE operation_type IN ('cash_withdrawal', 'cash_deposit')
        ) AS bank_total,
        (
            SELECT coalesce(sum(amount), 0)
            FROM {{ ref('stg_manual') }}
            WHERE account_type = 'cash'
        ) AS entries_total
)

SELECT wallet_balance, bank_total, entries_total
FROM totals
WHERE wallet_balance IS DISTINCT FROM bank_total + entries_total
