{% import "_macros.md" as macros with context -%}

<div align="center">
  <img width="500px" alt="logo" src="logo_index.png"/></a>
  <br/>
  <p><i> {{ _('NVIDIA vGPU Archive is a project inspired by <a href = "https://msdn.itellyou.cn/" >MSDN ITellYou</a>') }} </i></p>

{{ macros.badge(_("Last Updated"), readme_meta.last_updated ,  "green") }} {{ macros.badge(_("Total Size"), macros.format_bytes(readme_meta.total_size),  "red") }} {{ macros.badge(_("Duplicate Ratio"), readme_meta.duplicate_ratio ,  "orange") }}  
{{ macros.badge(_("Driver Counts"), readme_meta.driver_count,  "blue") }} {{ macros.badge(_("Cloud Gaming Driver Count"), readme_meta.gaming_driver_count,  "purple") }} {{ macros.badge(_("Non-Driver Count"), readme_meta.non_driver_count,  "black") }} 

{{ macros.language_bar(languages) }}

</div>

## {{ _("About") }}

{{ _("The **vGPU Archive Index** is an open catalog of NVIDIA vGPU drivers and related files preserved for archival and reference use. Entries include release metadata, checksums, Internet Archive download links, and file listings where available.") }}

{{ _("The index is generated from the archive database and updated periodically after files are downloaded, uploaded, and verified.") }}
{% if not language.is_default %}
{{ _("Driver names and descriptions are NVIDIA's own and are kept in English, so that they match NVIDIA's documentation and file names.") }}
{% endif %}
## {{ _("Web Index") }}

{{ _("For faster search and filtering, use the web interface:") }}

> [{{ _("Enter Web Search") }}]({{ web_index_url }})

{{ _("You can also browse the Markdown index below.") }}

## {{ _("How to Use This Index") }}

- {{ _("Choose a section and platform from the tables below.") }}
- {{ _("Open a detail page to view metadata, checksums, filenames, and download links.") }}
- {{ _("Prefer torrent downloads when possible; Internet Archive provides both torrent and HTTP options.") }}

## {{ _("Index") }}

### {{ _("Drivers") }}

{{ macros.table_index(driver_indexes, "platformName", True) }}

### {{ _("Non-Drivers / Misc") }}

{{ macros.table_index(non_driver_indexes, "platformName", False) }}

### {{ _("Cloud Gaming Drivers") }} 

{{ _("These drivers are indexed from NVIDIA's public [AWS S3 gaming driver listing](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/nvidia-gaming-driver.html). They provide host and GRID vGaming support for devices including Tesla P40, P4, T10, T4, V100 PCIE 32GB, RTX 8000, RTX 6000.") }}  

{{ macros.table_index(gaming_driver_indexes, "platformName", True) }}
