-- stg_isracard leaves out the partial charges of a purchase, as the purchase has its own
-- row (section unknown). If a card has more of them than such purchases, some purchase is
-- missing and its money is counted nowhere.
SELECT card_owner
FROM {{ source('raw', 'raw_isracard') }}
GROUP BY card_owner
HAVING coalesce(sum(charge_amount) FILTER (WHERE purchase_date IS NULL AND merchant LIKE 'חיוב חודשי%'), 0)
     > coalesce(sum(charge_amount) FILTER (WHERE purchase_date IS NOT NULL AND section = 'unknown'), 0)
