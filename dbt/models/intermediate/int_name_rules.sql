-- Ephemeral: a view on the bot's tables would block their restore and migrations.
{{ config(materialized='ephemeral') }}

SELECT DISTINCT ON (upper(btrim(pattern)))
    upper(btrim(pattern)) AS name,
    category_id,
    priority,
    id
FROM {{ source('app', 'merchant_rules') }}
-- A legacy rule works as an exact one: names are never matched in part.
WHERE match_type IN ('exact', 'legacy')
  AND min_abs_amount IS NULL
  AND max_abs_amount IS NULL
ORDER BY upper(btrim(pattern)), priority, id
