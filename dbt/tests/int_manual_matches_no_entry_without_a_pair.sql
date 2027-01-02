-- Entries on a card without a statement row, although the statements for their date are already there.
-- The purchase may be in a statement with another amount, date or card, and then it counts twice.
-- A warning, not an error: somebody has to look at the entry and correct it in the bot.
{{ config(severity='warn') }}

SELECT
    entries.entry_id,
    entries.entry_date,
    entries.item_name,
    entries.amount
FROM {{ ref('int_manual_matches') }} AS matches
INNER JOIN {{ ref('stg_manual') }} AS entries USING (entry_id)
WHERE matches.match_type IS NULL
  AND NOT matches.is_waiting_for_statement
