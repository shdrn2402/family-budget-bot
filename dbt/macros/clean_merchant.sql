{# The name of a shop as the rules know it: the same steps as clean_name in budget_core/categorize.py.
   The two phrases are text of Isracard that is not part of the name. The names of app.merchant_names
   and the legal suffixes are applied in the model. #}
{% macro clean_merchant(merchant) -%}
btrim(regexp_replace(
    replace(replace(
        regexp_replace(upper({{ merchant }}), '[\d.*-]+', ' ', 'g'),
        'עסקה באילת', ''),
        'תשלום', ''),
    '\s+', ' ', 'g'))
{%- endmacro %}
