{# A model goes to exactly the schema it names. By default dbt would add the schema
   of the profile in front, for example staging_marts. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
{{ (custom_schema_name or target.schema) | trim }}
{%- endmacro %}
