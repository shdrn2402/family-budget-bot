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
        CASE WHEN coalesce(manual_category_id, category_id) IS NOT NULL THEN 'ledger' END AS category_source,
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

typed_entries AS
(
    SELECT
        entries.user_id,
        entries.message_id,
        entries.item_no,
        entries.expense_date AS entry_date,
        coalesce(actions.new_name, entries.item_name) AS item_name,
        entries.comment,
        -- A new amount is kept as typed, so it can have a decimal comma.
        abs(coalesce(replace(actions.new_amount, ',', '.')::numeric, entries.amount)) AS abs_amount,
        entries.account_id,
        actions.new_category_id::integer AS hand_category_id,
        -- INCOME_KEYWORDS in bot/services/expense.py. As in the bot, a new name does not change them.
        regexp_split_to_array(entries.item_name, '\s+')
            && ARRAY['доход', 'зарплата', 'подработка', 'премия', 'плюс', 'income', 'salary'] AS has_income_word
    FROM {{ source('raw', 'raw_bot') }} AS entries
    LEFT JOIN last_actions AS actions USING (user_id, message_id, item_no)
    WHERE actions.is_deleted IS NOT TRUE
),

categorized_entries AS
(
    SELECT
        typed_entries.*,
        -- 13 is the category "Other Income".
        coalesce(hand_category_id, first_rule.category_id, CASE WHEN has_income_word THEN 13 END) AS category_id
    FROM typed_entries
    -- A rule for the name with the comment goes before a rule for the name alone.
    -- A legacy rule works as an exact one: names are never matched in part.
    LEFT JOIN LATERAL
    (
        SELECT rules.category_id
        FROM {{ source('app', 'merchant_rules') }} AS rules
        WHERE rules.match_type IN ('exact', 'legacy')
          AND rules.min_abs_amount IS NULL
          AND rules.max_abs_amount IS NULL
          AND upper(btrim(rules.pattern)) IN
          (
              upper(btrim(concat_ws(' ', typed_entries.item_name, typed_entries.comment))),
              upper(btrim(typed_entries.item_name))
          )
        ORDER BY
            upper(btrim(rules.pattern)) = upper(btrim(concat_ws(' ', typed_entries.item_name, typed_entries.comment))) DESC,
            rules.priority,
            rules.id
        LIMIT 1
    ) AS first_rule ON TRUE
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
        entries.entry_date,
        entries.item_name,
        entries.comment,
        -- The amount is typed without a sign. As in the bot, the category decides it:
        -- 1 is Income, 2 is Transfer, which keeps the sign of the words, the others are expenses.
        CASE
            WHEN categories.parent_id = 1 THEN 1
            WHEN categories.parent_id = 2 AND entries.has_income_word THEN 1
            ELSE -1
        END * entries.abs_amount AS amount,
        entries.account_id,
        entries.category_id,
        CASE
            WHEN entries.hand_category_id IS NOT NULL THEN 'hand'
            WHEN entries.category_id IS NOT NULL THEN 'rule'
        END AS category_source,
        NULL::text AS voucher
    FROM categorized_entries AS entries
    LEFT JOIN {{ source('budget', 'categories') }} AS categories ON categories.id = entries.category_id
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
    all_entries.category_source,
    all_entries.voucher
FROM all_entries
LEFT JOIN {{ source('budget', 'accounts') }} AS accounts ON accounts.id = all_entries.account_id
LEFT JOIN own_cards ON own_cards.owner_id = all_entries.user_id
WHERE all_entries.entry_date >= '{{ var("start_date") }}'::date
