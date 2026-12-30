{# With the target prod a model goes to exactly the schema it names. With any other
   target all models go to the schema of the target, for example dbt_dev. #}
{% macro generate_schema_name(custom_schema_name, node) -%}
{{ generate_schema_name_for_env(custom_schema_name, node) }}
{%- endmacro %}
