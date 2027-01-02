-- A new operation type must be put into one of the two lists, and into spending if it belongs there.
-- Without this test its money would be counted nowhere and nobody would know.
SELECT operation_type, count(*) AS row_count
FROM {{ ref('stg_leumi') }}
WHERE
    (
        -- Spending. For cash_withdrawal only the fee of the ATM.
        operation_type IN ('cheque', 'interest', 'loan_payment', 'bank_fee', 'transfer_out', 'cash_withdrawal')
        -- Not spending.
        OR operation_type IN
        (
            'card_charge', 'cash_deposit', 'own_transfer', 'savings_short', 'savings_long', 'savings_return',
            'loan_received', 'loan_closing', 'salary', 'benefit', 'transfer_in'
        )
    ) IS NOT TRUE
GROUP BY operation_type
