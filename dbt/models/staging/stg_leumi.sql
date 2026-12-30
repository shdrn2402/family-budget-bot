WITH numbered_rows AS
(
    SELECT
        *,
        -- Equal operations inside one statement are all real, so they get different numbers.
        row_number() OVER
        (
            PARTITION BY file_name, date, description, reference, credit, debit
            ORDER BY row_number
        ) AS repeat_number
    FROM {{ source('raw', 'raw_leumi') }}
),

ranked_rows AS
(
    SELECT
        *,
        -- Statements overlap, so an operation can come in two files. The later file has rank 1.
        row_number() OVER
        (
            PARTITION BY date, description, reference, credit, debit, repeat_number
            ORDER BY file_name DESC
        ) AS file_rank
    FROM numbered_rows
),

typed_rows AS
(
    SELECT
        *,
        coalesce(credit, 0) - coalesce(debit, 0) AS amount,
        -- The first matching rule wins, so the order matters.
        CASE
            WHEN description LIKE 'ISRACARD%' THEN 'card_charge'
            WHEN code = '271' THEN 'cash_withdrawal'
            WHEN description LIKE 'ATM CASH DEPOSIT%' THEN 'cash_deposit'
            -- A deposit that the bank leaves without a reference.
            WHEN description = 'CREDIT' AND reference IS NULL THEN 'cash_deposit'
            WHEN description LIKE 'SOC INS%' THEN 'benefit'
            WHEN description = 'CREDIT' AND reference = '83378' THEN 'benefit'
            WHEN description = 'CREDIT' THEN 'salary'
            WHEN description LIKE 'BIT RCPT FROM%' THEN 'own_transfer'
            WHEN description LIKE '%RCPT FROM%' THEN 'transfer_in'
            WHEN description LIKE 'CHQ.WITHD%' THEN 'cheque'
            WHEN code = '272' THEN 'transfer_out'
            WHEN code = '240' THEN 'loan_received'
            -- With the reference 8888888 it is a regular payment.
            WHEN code = '290' AND reference <> '8888888' THEN 'loan_closing'
            WHEN code IN ('290', '293') THEN 'loan_payment'
            WHEN code IN ('495', '475', '225') THEN 'interest'
            WHEN description LIKE 'MON.DEP: Flexible%' THEN 'savings_short'
            WHEN description LIKE 'MON.DEP: Home%' THEN 'savings_long'
            WHEN code = '323' OR description LIKE 'Tax saving%' THEN 'savings_return'
            WHEN code = '374' THEN 'bank_fee'
        END AS operation_type
    FROM ranked_rows
    WHERE file_rank = 1
)

SELECT
    file_name,
    row_number,
    date AS transaction_date,
    operation_type,
    description,
    reference,
    code,
    amount,
    -- Cash comes in tens, so the rest of the amount is the fee of the ATM. It is part of amount.
    CASE WHEN operation_type = 'cash_withdrawal' THEN amount % 10 END AS atm_fee,
    balance
FROM typed_rows
WHERE date >= '{{ var("start_date") }}'::date
