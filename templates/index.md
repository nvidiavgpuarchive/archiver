{# 
Paramters: 
list[JinjaBreadcrumb], list[JinjaIndex], str : cur_option
 #}
{% import "_macros.md" as macros with context -%}
{{ macros.breadcrumbs(breadcrumbs) }}


{{ macros.table_index(indexes, cur_option) }}


{{ macros.other_languages(languages) }}
