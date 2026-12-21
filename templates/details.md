{# 
Paramters: 
list[JinjaBreadcrumb], JinjaEntry
 #}
{% import "_macros.md" as macros with context -%}
{{ macros.breadcrumbs(breadcrumbs) }}

### {{ entry.file.filenames[0] if entry.file.filenames else _("No Title") }}

{% if entry.file.filenames|length > 1 -%}
{% for name in entry.file.filenames[1:] -%}
> {{ name }} {{ '  ' }}
{% endfor %}
{% endif -%}


{% set torrent_link = 'https://archive.org/download/' + entry.identifier + '/'+ entry.identifier +  '_archive.torrent' -%}
{# The file itself: archive.org/compress/ would zip the whole item on the fly. -#}
{% set http_link = 'https://archive.org/download/' + entry.identifier + '/' + (entry.file.filenames[0] | urlencode) if entry.file.filenames else 'https://archive.org/details/' + entry.identifier -%}
{% set ia_page_link = 'https://archive.org/details/' + entry.identifier -%}

| **{{ _("File Size") }}** | **{{ _("Torrent") }}**  | **{{ _("HTTP Link") }}** | **{{ _("Internet Archive") }}** |
|:-------------:|:------------:|:-------------:|:--------------------:|
| {{ macros.format_bytes(entry.file.size) }} |  [{{ _("Download") }}]({{ torrent_link }})       | [{{ _("Download") }}]({{ http_link }}) | [{{ _("View Page") }}]({{ ia_page_link }})       |

#### {{ _("Meta") }}

<table>
{% for key, value in entry.meta.items() -%}
{% if key not in ['description', 'downloadId'] -%}
<tr><td><strong>{{ field_label(key) }}</strong></td><td>{{ value if value is string else '<code>' + value|string + '</code>' }}</td></tr>
{% endif -%}
{% endfor -%}
</table>

#### {{ _("Zip Content") }}

*{{ _("MD5 Checksum") }}: `{{ entry.file.md5 }}`*

{% if '<pre><code>' in entry.ia_meta.description -%}
{% set pre_content = entry.ia_meta.description.split('<pre><code>')[-1].split('</code></pre>')[0] -%}
```text
{% for line in pre_content.split('\n') if line -%}
{{ line }}
{% endfor -%}
```
{% endif %}
{{ macros.other_languages(languages) }}
