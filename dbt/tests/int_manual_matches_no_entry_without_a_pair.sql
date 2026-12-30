-- Entries on a card without a statement row, although the statements for their date are already there.
-- The purchase may be in a statement with another amount, date or card, and then it counts twice.
-- A warning, not an error: somebody has to look at the entry and correct it in the bot.
{{ config(severity='warn') }}

WITH last_purchases AS
(
    SELECT card_owner, max(purchase_date) AS last_purchase_date
    FROM {{ ref('stg_isracard') }}
    GROUP BY card_owner
)

SELECT
    entries.entry_id,
    entries.entry_date,
    entries.item_name,
    entries.amount
FROM {{ ref('int_manual_matches') }} AS matches
INNER JOIN {{ ref('stg_manual') }} AS entries USING (entry_id)
-- An entry can be paired with a purchase on its own card or on the shared one, up to 3 days later.
INNER JOIN last_purchases AS own_card ON own_card.card_owner = entries.account
INNER JOIN last_purchases AS family_card ON family_card.card_owner = 'Family'
WHERE matches.match_type IS NULL
  AND entries.entry_date + 3 <= least(own_card.last_purchase_date, family_card.last_purchase_date)
