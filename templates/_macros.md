{##}
{#{% macro format_bytes(size) -%}#}
{#{% if size < 1024 -%}{{ size }} B{%- elif size < 1024 * 1024 -%}{{ '%.2f' | format(size / 1024) }} KB{%- elif size < 1024 * 1024 * 1024 -%}{{ '%.2f' | format(size / (1024 * 1024)) }} MB{%- else -%}{{ '%.2f' | format(size / (1024 * 1024 * 1024)) }} GB{%- endif %}#}
{#{%- endmacro %}#}

{% macro format_bytes(size) -%}
{{ size if size < 1024 else ('%.2f' | format(size / 1024)) + ' KB' if size < 1024**2 else ('%.2f' | format(size / 1024**2)) + ' MB' if size < 1024**3 else ('%.2f' | format(size / 1024**3)) + ' GB' if size < 1024**4 else ('%.2f' | format(size / 1024**4)) + ' TB' if size < 1024**5 else ('%.2f' | format(size / 1024**5)) + ' PB' if size < 1024**6 else ('%.2f' | format(size / 1024**6)) + ' EB' }}
{%- endmacro %}



{% macro badge(subject,status, color) -%}
    {% set base_url = "https://flat.badgen.net/static/" -%}
    {% set badge_url = (base_url + subject | badge_text + '/' + status | badge_text + '/' + color )  -%}
    <img src="{{ badge_url }}" />
{%- endmacro %}


{% macro breadcrumbs(jinja_breadcrumbs) %}
{%- for item in jinja_breadcrumbs -%}
    {%- if loop.last -%}
        **{{ item.name }}**
    {%- else -%}
        [{{ item.name }}]({{ item.url }})  > {{ " " }}
    {%- endif -%}
{%- endfor %}
{% endmacro %}


{% macro table_filelist(filelists) -%}
{% set columns = [
  {"key": "description", "always": true},
  {"key": "version"},
  {"key": "platformName"},
  {"key": "platformVersion"},
  {"key": "releaseDate"},
] -%}
{% set visible = [] -%}
{% for col in columns -%}
    {% set ns = namespace(show=col.always|default(false)) -%}
    {% for d in filelists -%}
        {% if d.entry.meta[col.key] -%}
            {% set ns.show = true -%}
        {% endif -%}
    {% endfor -%}
    {% if ns.show -%}
        {% set _ = visible.append(col) -%}
    {% endif -%}
{% endfor -%}
|{% for col in visible %} {{ field_label(col.key) }} |{% endfor %} {{ _("Actions") }} |
|{% for col in visible %} --- |{% endfor %} :---: |
{% for d in filelists -%}
|{% for col in visible %} {{ d.entry.meta[col.key] }} |{% endfor %} [{{ _("View Details") }}]({{ d.url }}) |
{% endfor -%}
{% endmacro -%}


{% macro table_index(indexes, cur_option, show_newest=False) -%}

| {{ field_label(cur_option) }} | {{ _("Last Updated") }} | {% if show_newest %}  {{ _("Latest Entry") }} | {% endif %} {{ _("Count") }} | | 
|---|:-------:|:-------:|:----:|{% if show_newest %}:---:| {% endif %} 
{% for index in indexes-%}
| {{ index.option_value }} | {{ index.newest_entry.entry.meta.releaseDate  }}|  {% if show_newest %}  [{{ _("View Latest") }}]({{ index.newest_entry.url }}) | {% endif %} {{index.result_cnt }} |  [{{ _("Browse") }}]({{ index.nextlevel_url }}) |
{% endfor-%}
{% endmacro -%}


{# The README's language line: the current language in bold, the others linked. #}
{% macro language_bar(languages) -%}
{% for l in languages -%}
{% if l.current %}**{{ l.name }}**{% else %}[{{ l.name }}]({{ l.url }}){% endif %}{% if not loop.last %} · {% endif %}
{%- endfor %}
{%- endmacro %}


{# A quiet line at the bottom of every other page: this page in the other languages. #}
{% macro other_languages(languages) -%}
<sub>{{ _("Also in:") }} {% for l in languages if not l.current -%}
[{{ l.name }}]({{ l.url }}){% if not loop.last %} · {% endif %}
{%- endfor %}</sub>
{%- endmacro %}
