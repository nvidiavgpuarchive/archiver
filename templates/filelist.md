{# 
Paramters: 
list[JinjaBreadcrumb], list[JinjaIndexFile]
 #}
{% import "_macros.md" as macros with context -%}
{{ macros.breadcrumbs(breadcrumbs) }}


{{ macros.table_filelist(filelists) }}


{{ macros.other_languages(languages) }}
