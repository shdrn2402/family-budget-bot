-- A table, not a view: a view on the bot's tables would block their restore and migrations.
{{ config(materialized='table') }}

WITH ledger_entries AS
(
    SELECT
        'transactions-' || id AS entry_id,
        'transactions' AS source,
        id AS transaction_id,
        user_id,
        NULL::bigint AS message_id,
        NULL::integer AS item_no,
        (date AT TIME ZONE 'Asia/Jerusalem')::date AS entry_date,
        -- The old import merged an entry into its Isracard row and moved the typed text to the comment.
        CASE WHEN source_type LIKE 'manual%' THEN description ELSE comment END AS item_name,
        CASE WHEN source_type LIKE 'manual%' THEN comment END AS comment,
        amount,
        account_id,
        coalesce(manual_category_id, category_id) AS category_id,
        CASE WHEN source_type LIKE 'manual%' THEN NULL ELSE substr(external_id, length('isracard_') + 1) END AS voucher
    FROM {{ source('budget', 'transactions') }}
    -- An entry with a message_id is in raw_bot too, so here it would count twice.
    WHERE message_id IS NULL
      AND
      (
          source_type LIKE 'manual%'
          -- Only typed text is in Russian, so other Isracard rows were not typed in.
          OR (external_id LIKE 'isracard\_%' AND comment ~* '[а-яё]')
      )
),

-- The last edit of each kind wins.
last_actions AS
(
    SELECT
        user_id,
        message_id,
        item_no,
        (array_agg(value ORDER BY id DESC) FILTER (WHERE action = 'set_amount'))[1] AS new_amount,
        (array_agg(value ORDER BY id DESC) FILTER (WHERE action = 'set_name'))[1] AS new_name,
        (array_agg(value ORDER BY id DESC) FILTER (WHERE action IN ('set_category', 'set_category_shop')))[1] AS new_category_id,
        bool_or(action = 'delete') AS is_deleted
    FROM {{ source('raw', 'raw_bot_actions') }}
    GROUP BY user_id, message_id, item_no
),

bot_entries AS
(
    SELECT
        concat_ws('-', 'raw_bot', entries.user_id, entries.message_id, entries.item_no) AS entry_id,
        'raw_bot' AS source,
        NULL::integer AS transaction_id,
        entries.user_id,
        entries.message_id,
        entries.item_no,
        entries.expense_date AS entry_date,
        coalesce(actions.new_name, entries.item_name) AS item_name,
        entries.comment,
        -- The amount is typed without a sign. As in the bot, a category set by hand decides it:
        -- 1 is Income, 2 is Transfer, which keeps the sign of the words, the others are expenses.
        -- The words are INCOME_KEYWORDS in bot/services/expense.py.
        CASE
            WHEN categories.parent_id = 1 THEN 1
            WHEN actions.new_category_id IS NOT NULL AND categories.parent_id IS DISTINCT FROM 2 THEN -1
            WHEN regexp_split_to_array(entries.item_name, '\s+')
                && ARRAY['доход', 'зарплата', 'подработка', 'премия', 'плюс', 'income', 'salary']
            THEN 1
            ELSE -1
        END
        -- A new amount is kept as typed, so it can have a decimal comma.
        * abs(coalesce(replace(actions.new_amount, ',', '.')::numeric, entries.amount)) AS amount,
        entries.account_id,
        actions.new_category_id::integer AS category_id,
        NULL::text AS voucher
    FROM {{ source('raw', 'raw_bot') }} AS entries
    LEFT JOIN last_actions AS actions USING (user_id, message_id, item_no)
    LEFT JOIN {{ source('budget', 'categories') }} AS categories ON categories.id = actions.new_category_id::integer
    WHERE actions.is_deleted IS NOT TRUE
),

all_entries AS
(
    SELECT * FROM ledger_entries
    UNION ALL
    SELECT * FROM bot_entries
),

-- One card per person, so that a second one does not repeat the entries.
own_cards AS
(
    SELECT DISTINCT ON (owner_id)
        owner_id,
        name->>'en' AS owner_name
    FROM {{ source('budget', 'accounts') }}
    WHERE type = 'card' AND owner_id IS NOT NULL
    ORDER BY owner_id, id
)

SELECT
    all_entries.entry_id,
    all_entries.source,
    all_entries.transaction_id,
    all_entries.user_id,
    all_entries.message_id,
    all_entries.item_no,
    own_cards.owner_name AS spent_by,
    all_entries.entry_date,
    all_entries.item_name,
    all_entries.comment,
    all_entries.amount,
    accounts.name->>'en' AS account,
    accounts.type AS account_type,
    all_entries.category_id,
    all_entries.voucher
FROM all_entries
LEFT JOIN {{ source('budget', 'accounts') }} AS accounts ON accounts.id = all_entries.account_id
LEFT JOIN own_cards ON own_cards.owner_id = all_entries.user_id
WHERE all_entries.entry_date >= '{{ var("start_date") }}'::date
