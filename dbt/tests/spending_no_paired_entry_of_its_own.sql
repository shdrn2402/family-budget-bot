-- A paired entry is the same purchase as its statement row, so a row of its own would count it twice.
SELECT spending.spending_id, matches.entry_id
FROM {{ ref('int_manual_matches') }} AS matches
INNER JOIN {{ ref('spending') }} AS spending
    ON spending.spending_id IN ('cash/' || matches.entry_id, 'waiting_entry/' || matches.entry_id)
WHERE matches.match_type IS NOT NULL
