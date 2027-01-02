-- A table, not a view: a view on the bot's tables would block their restore and migrations.
{{ config(materialized='table') }}

WITH RECURSIVE purchases AS
(
    SELECT
        file_name,
        row_number,
        card_owner,
        purchase_date,
        merchant,
        amount,
        original_amount,
        instalment_number,
        instalment_count,
        ltrim(voucher, '0') AS voucher,
        -- The limits of a rule are for the price of the whole purchase, not for one payment.
        CASE WHEN instalment_count IS NULL THEN abs(amount) ELSE abs(original_amount) END AS price
    FROM {{ ref('stg_isracard') }}
),

-- Categories chosen in the bot for one purchase. The older ones are in the ledger.
all_hand_categories AS
(
    SELECT
        1 AS step,
        voucher,
        category_id,
        updated_at,
        NULL::integer AS transaction_id
    FROM {{ source('app', 'purchase_categories') }}

    UNION ALL

    SELECT
        2 AS step,
        ltrim(substr(external_id, length('isracard_') + 1), '0') AS voucher,
        manual_category_id AS category_id,
        NULL::timestamptz AS updated_at,
        id AS transaction_id
    FROM {{ source('budget', 'transactions') }}
    WHERE external_id LIKE 'isracard\_%'
      AND manual_category_id IS NOT NULL
),

hand_categories AS
(
    SELECT DISTINCT ON (voucher)
        voucher,
        category_id,
        step,
        updated_at
    FROM all_hand_categories
    ORDER BY voucher, step, transaction_id DESC
),

typed_categories AS
(
    SELECT
        matches.file_name,
        matches.row_number,
        entries.category_id
    FROM {{ ref('int_manual_matches') }} AS matches
    INNER JOIN {{ ref('stg_manual') }} AS entries USING (entry_id)
    WHERE matches.statement = 'isracard'
      AND entries.category_id IS NOT NULL
),

-- Both belong to one payment, but all payments of a purchase in instalments get them.
-- The last choice by hand wins. An entry is usually paired with the first payment.
known_categories AS
(
    SELECT
        purchases.file_name,
        purchases.row_number,
        CASE
            WHEN purchases.instalment_count IS NULL THEN hand.category_id
            ELSE first_value(hand.category_id) OVER
            (
                same_purchase
                ORDER BY
                    hand.category_id IS NULL,
                    hand.step,
                    hand.updated_at DESC,
                    purchases.instalment_number DESC,
                    purchases.file_name,
                    purchases.row_number
            )
        END AS hand_category_id,
        CASE
            WHEN purchases.instalment_count IS NULL THEN typed.category_id
            ELSE first_value(typed.category_id) OVER
            (
                same_purchase
                ORDER BY typed.category_id IS NULL, purchases.instalment_number, purchases.file_name, purchases.row_number
            )
        END AS typed_category_id
    FROM purchases
    LEFT JOIN hand_categories AS hand ON hand.voucher = purchases.voucher
    LEFT JOIN typed_categories AS typed
        ON typed.file_name = purchases.file_name
        AND typed.row_number = purchases.row_number
    WINDOW same_purchase AS
    (
        PARTITION BY
            purchases.card_owner,
            purchases.merchant,
            purchases.purchase_date,
            purchases.original_amount,
            purchases.instalment_count
    )
),

-- Every Bit payment a card row could belong to. The card statement does not say who got the money.
bit_candidates AS
(
    SELECT
        purchases.file_name,
        purchases.row_number,
        payments.recipient,
        concat_ws('/', purchases.file_name, purchases.row_number) AS purchase_row,
        concat_ws('/', payments.file_name, payments.row_number) AS payment_row,
        row_number() OVER
        (
            ORDER BY
                abs(purchases.purchase_date - payments.payment_date),
                purchases.purchase_date - payments.payment_date,
                purchases.file_name,
                purchases.row_number,
                payments.file_name,
                payments.row_number
        ) AS candidate_number
    FROM purchases
    INNER JOIN {{ ref('stg_bit') }} AS payments
        ON payments.direction = 'Debit'
        -- The older export has the payment methods in Hebrew.
        AND payments.payment_method IN ('Credit Card', 'כרטיס אשראי')
        AND payments.amount = -purchases.amount
        AND payments.payment_date BETWEEN purchases.purchase_date - 3 AND purchases.purchase_date + 3
    WHERE purchases.merchant ~* 'BIT\M'
      AND purchases.instalment_count IS NULL
),

-- Goes down the list and takes the next candidate whose card row and Bit payment are both still free.
bit_matches AS
(
    SELECT
        0::bigint AS candidate_number,
        ARRAY[]::text[] AS used_purchases,
        ARRAY[]::text[] AS used_payments

    UNION ALL

    SELECT
        next_match.candidate_number,
        bit_matches.used_purchases || next_match.purchase_row,
        bit_matches.used_payments || next_match.payment_row
    FROM bit_matches
    CROSS JOIN LATERAL
    (
        SELECT candidate_number, purchase_row, payment_row
        FROM bit_candidates
        WHERE bit_candidates.candidate_number > bit_matches.candidate_number
          AND bit_candidates.purchase_row <> ALL(bit_matches.used_purchases)
          AND bit_candidates.payment_row <> ALL(bit_matches.used_payments)
        ORDER BY bit_candidates.candidate_number
        LIMIT 1
    ) AS next_match
),

bit_recipients AS
(
    SELECT
        bit_candidates.file_name,
        bit_candidates.row_number,
        bit_candidates.recipient
    FROM bit_candidates
    INNER JOIN bit_matches USING (candidate_number)
),

-- Names are matched once per merchant, not once per row.
cleaned_merchants AS
(
    SELECT
        merchant,
        {{ clean_merchant('merchant') }} AS clean_name
    FROM (SELECT DISTINCT merchant FROM purchases) AS merchants
),

shops AS
(
    SELECT
        cleaned_merchants.merchant,
        CASE
            WHEN known_names.canonical_name IS NOT NULL THEN known_names.canonical_name
            WHEN length(short_names.short_name) > 1 THEN short_names.short_name
        END AS shop
    FROM cleaned_merchants
    LEFT JOIN LATERAL
    (
        SELECT names.canonical_name
        FROM {{ source('app', 'merchant_names') }} AS names
        WHERE cleaned_merchants.clean_name <> ''
          -- Only whole words count, as in whole_words in budget_core/categorize.py.
          -- The patterns are written for Python, where \b is the edge of a word. In Postgres it is \y.
          AND cleaned_merchants.clean_name ~ ('\y(?:' || replace(names.pattern, '\b', '\y') || ')\y')
        ORDER BY names.priority, names.id
        LIMIT 1
    ) AS known_names ON TRUE
    CROSS JOIN LATERAL
    (
        -- LEGAL_SUFFIXES in budget_core/categorize.py.
        SELECT btrim(regexp_replace(cleaned_merchants.clean_name, ' (בע"מ|בעמ|בע\?מ|בע)$', '')) AS short_name
    ) AS short_names
),

shop_rules AS
(
    SELECT
        shops.merchant,
        first_rule.category_id
    FROM shops
    CROSS JOIN LATERAL
    (
        SELECT name_rules.category_id
        FROM {{ ref('int_name_rules') }} AS name_rules
        WHERE name_rules.name IN (upper(shops.shop), upper(btrim(shops.merchant)))
        ORDER BY name_rules.priority, name_rules.id
        LIMIT 1
    ) AS first_rule
),

-- Rules whose text is in the name of the shop, from the start of a word. Most of them have limits.
-- MATERIALIZED, so that the names are not compared again for every purchase.
amount_rules AS MATERIALIZED
(
    SELECT
        shops.merchant,
        rules.category_id,
        rules.min_abs_amount,
        rules.max_abs_amount,
        rules.priority,
        rules.id
    FROM shops
    INNER JOIN {{ source('app', 'merchant_rules') }} AS rules
        ON rules.match_type = 'contains'
        -- The pattern is plain text, so its punctuation is escaped.
        AND upper(shops.shop) ~ ('\m' || regexp_replace(upper(btrim(rules.pattern)), '([^\w\s])', '\\\1', 'g'))
)

SELECT
    purchases.file_name,
    purchases.row_number,
    shops.shop,
    bit_recipients.recipient AS bit_recipient,
    -- The first one that gives a category wins. The order is the same in both columns.
    coalesce
    (
        known_categories.hand_category_id,
        known_categories.typed_category_id,
        recipient_rules.category_id,
        shop_rules.category_id,
        amount_rule.category_id
    ) AS category_id,
    CASE
        WHEN known_categories.hand_category_id IS NOT NULL THEN 'hand'
        WHEN known_categories.typed_category_id IS NOT NULL THEN 'typed_entry'
        WHEN recipient_rules.category_id IS NOT NULL THEN 'bit_recipient'
        WHEN shop_rules.category_id IS NOT NULL THEN 'shop_rule'
        WHEN amount_rule.category_id IS NOT NULL THEN 'amount_rule'
    END AS category_source
FROM purchases
INNER JOIN known_categories USING (file_name, row_number)
INNER JOIN shops USING (merchant)
LEFT JOIN bit_recipients USING (file_name, row_number)
LEFT JOIN {{ ref('int_name_rules') }} AS recipient_rules ON recipient_rules.name = upper(btrim(bit_recipients.recipient))
LEFT JOIN shop_rules USING (merchant)
LEFT JOIN LATERAL
(
    SELECT amount_rules.category_id
    FROM amount_rules
    WHERE amount_rules.merchant = purchases.merchant
      AND (amount_rules.min_abs_amount IS NULL OR purchases.price > amount_rules.min_abs_amount)
      AND (amount_rules.max_abs_amount IS NULL OR purchases.price <= amount_rules.max_abs_amount)
    ORDER BY amount_rules.priority, amount_rules.id
    LIMIT 1
) AS amount_rule ON TRUE
